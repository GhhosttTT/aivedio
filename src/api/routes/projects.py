"""
项目管理 API 路由

提供项目的 CRUD 操作和剧本生成功能
"""

from fastapi import APIRouter, HTTPException, status, Query, Depends, UploadFile, File
from typing import Optional
from pathlib import Path
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
import shutil
import json
import tempfile
import os
from datetime import datetime, timedelta, timezone

from src.api.schemas import (
    ProjectCreate,
    ProjectUpdate,
    ProjectResponse,
    ProjectListResponse,
    GenerateScriptRequest,
    RegenerateSceneRequest,
    RepairQueueAutoRunRequest,
    RepairQueueAutoRunResponse,
    RepairSceneRequest,
    MessageResponse,
    ProductionTaskResponse,
    SpatialAssetFreezeRequest,
    SpatialAssetPackResponse,
    ContinuityAssetFreezeRequest,
    ContinuityAssetPackResponse,
    VisualStyleFreezeRequest,
    VisualStyleAssetPackResponse,
    WorkflowProfileFreezeRequest,
    WorkflowProfileResponse,
    StoryRoomApprovalRequest,
    StoryRoomApprovalResponse,
    HumanReviewDecisionRequest,
    ShotDecompositionRequest,
)
from src.api.dependencies import get_current_user, require_project_access
from src.services.project_manager import ProjectManager
from src.services import union_reference
from src.services.script_generator import ScriptGenerator, ScriptParseError
from src.services.task_orchestrator import TaskOrchestrator
from src.services.production_readiness import clear_production_readiness_cache, get_cached_production_readiness
from src.services.spatial_control_assets import SpatialControlAssetService
from src.services.continuity_asset_pack import ContinuityAssetPackService
from src.services.visual_style_assets import VisualStyleAssetService
from src.services.production_workflow_profile import ProductionWorkflowProfileService
from src.services.quality_loop import build_quality_loop_plan
from src.services.repair_queue import repair_execution_mode
from src.services.repair_plan import build_repair_execution_plan
from src.services.generation_quality_scorecard import build_generation_quality_scorecard
from src.services.video_review_validation import baseline_gates_passed, normalized_review_error
from src.services.generation_review import (
    file_hash,
    invalidate_quality_reports_without_current_media,
    require_passed,
)
from src.services.story_room_quality import StoryRoomQualityService
from src.services.delivery_package import DeliveryPackageError, build_delivery_package, verify_delivery_package
from src.services.topic_brief import TopicBriefService
from src.services.platform_export import PLATFORM_EXPORT_PRESETS, PlatformExportError, export_platform_video
from src.services.repair_budget import RepairBudget
from src.services.repair_cycle import RepairCycleStore
from src.services.human_review import HumanReviewStore
from src.services.content_safety_audit import ContentSafetyAuditService
from src.services.baseline_comparison_history import BaselineComparisonHistoryStore
from src.services.continuity_audit import ContinuityAuditService
from src.services.rhythm_audit import RhythmAuditService
from src.services.episode_style_consistency import EpisodeStyleConsistencyService
from src.services.character_identity_consistency import CharacterIdentityConsistencyService
from src.services.dialogue_delivery_audit import DialogueDeliveryAuditService
from src.services.generation_context_audit import GenerationContextAuditService
from src.services.atomic_video_motion_audit import AtomicVideoMotionAuditService
from src.services.first_frame_consistency_audit import FirstFrameConsistencyAuditService
from src.services.shot_decomposition_service import (
    ShotDecompositionError,
    ShotDecompositionService,
)
from src.database.session import get_db_session
from src.database.models import Character, Project, ProjectStatus, Scene
from src.config import settings
from src.services.generation_provider import (
    _seedance_api_format,
    _seedance_duration_bounds,
    _seedance_model,
    _seedance_model_is_10,
    _seedance_model_is_25,
    _seedance_model_supports_first_last_frame,
    _seedance_supported_resolutions,
)
from src.utils.logger import get_logger
from src.utils.storage import storage_manager

logger = get_logger(__name__)

router = APIRouter(prefix="/api/projects", tags=["项目管理"], dependencies=[Depends(require_project_access)])


class TrialSubmission(BaseModel):
    signature_version: int
    revision: str = Field(min_length=64, max_length=64)
    only_missing: bool = Field(default=True, strict=True)


@router.post("/{project_id}/scenes/{scene_number}/local-preview", status_code=202)
def start_local_scene_preview(project_id: int, scene_number: int,
                              db_session: Session = Depends(get_db_session),
                              request: TrialSubmission | None = None):
    from src.api.auth import create_access_token
    from src.services import preview_jobs
    from src.services.local_previews import PREVIEW_SIGNATURE_VERSION
    from src.tasks.video_tasks import preview_scene_video_task, _preview_scene_signature

    scene = db_session.query(Scene).filter(Scene.project_id == project_id, Scene.scene_number == scene_number).first()
    if not scene:
        raise HTTPException(404, "分镜不存在")
    try:
        scene_signature = _preview_scene_signature(scene)
        if request and (request.signature_version != PREVIEW_SIGNATURE_VERSION or request.revision != scene_signature):
            raise HTTPException(409, "分镜、首帧或服务版本已变化，请刷新后重新选择")
        job_id, submit = preview_jobs.reserve(project_id, scene.id, scene_signature,
                                              only_missing=request is None or request.only_missing)
        state = "queued"
        if not submit:
            job = preview_jobs.current_job(project_id, scene.id)
            if job.get("job_id") == job_id and job.get("state") == "running":
                state = "running"
    except (OSError, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc
    try:
        token = create_access_token({"kind": "scene_preview", "project_id": project_id,
                                     "scene_number": scene_number, "scene_id": scene.id,
                                     "scene_signature": scene_signature, "job_id": job_id,
                                     "managed": True}, timedelta(hours=6))
        if submit:
            preview_scene_video_task.apply_async(
                args=[project_id, scene.id, scene_signature], kwargs={"managed": True},
                task_id=job_id, queue="video", expires=preview_jobs.QUEUE_SECONDS,
            )
    except Exception as exc:
        if submit:
            preview_jobs.finish(project_id, scene.id, job_id, "failed", queued_only=True)
        logger.error("Local scene preview submission failed: {}", exc)
        raise HTTPException(503, "预览任务提交失败，请检查任务队列") from exc
    return {"preview_token": token, "status": state, "reused": not submit}


@router.get("/{project_id}/scenes/{scene_number}/local-preview")
def get_local_scene_preview(project_id: int, scene_number: int, preview_token: str = Query(...),
                            db_session: Session = Depends(get_db_session)):
    from celery.result import AsyncResult
    from src.api.auth import decode_access_token
    from src.tasks.celery_app import celery_app
    from src.tasks.video_tasks import _preview_scene_signature

    payload = decode_access_token(preview_token) or {}
    if (payload.get("token_type") != "access" or payload.get("kind") != "scene_preview"
            or payload.get("project_id") != project_id or payload.get("scene_number") != scene_number
            or not isinstance(payload.get("job_id"), str)):
        raise HTTPException(404, "预览任务不存在或已过期")
    scene = db_session.query(Scene).filter(Scene.project_id == project_id, Scene.scene_number == scene_number).first()
    try:
        current = bool(scene and scene.id == payload.get("scene_id")
                       and _preview_scene_signature(scene) == payload.get("scene_signature"))
    except (OSError, ValueError):
        current = False
    if not current:
        return {"status": "failed", "error": "分镜或关键帧已更新，本次预览已过期"}
    from src.services import preview_jobs
    import time

    job_id = payload["job_id"]
    job = {}
    try:
        completed = preview_jobs.completed_take(project_id, scene.id, job_id, payload["scene_signature"])
        if completed:
            return completed
        if payload.get("managed"):
            job = preview_jobs.current_job(project_id, scene.id)
            if job.get("job_id") != job_id:
                return {"status": "failed", "error": "试拍任务已被替换，请刷新分镜记录"}
            if job.get("signature") != payload["scene_signature"]:
                return {"status": "failed", "error": "分镜已更新，请刷新试拍记录"}
            if job["state"] == "running" and job.get("worker_lock"):
                return {"status": "running"}
            if job["state"] in {"completed", "failed"}:
                completed = preview_jobs.completed_take(project_id, scene.id, job_id, payload["scene_signature"])
                if completed:
                    return completed
            if job["state"] == "completed":
                return {"status": "failed", "error": "试拍文件或检查记录已失效，请刷新核对"}
            if job["state"] == "failed":
                return {"status": "failed", "error": "试拍中断，请检查工作进程和生成配置后重试"}
            if job["until"] <= time.time():
                return {"status": "failed", "error": "试拍任务超时，请核对队列后重试"}
    except (ValueError, OSError) as exc:
        raise HTTPException(409, "无法核对试拍任务和素材，请刷新后重试") from exc
    from celery.exceptions import BackendError
    from kombu.exceptions import OperationalError
    from redis.exceptions import RedisError
    try:
        result = AsyncResult(job_id, app=celery_app)
        state = result.state
        error = result.result if state in {"FAILURE", "REVOKED"} else None
    except (OSError, BackendError, OperationalError, RedisError, RuntimeError) as exc:
        if job:
            return {"status": job["state"]}
        raise HTTPException(503, "暂时无法连接试拍队列，请稍后重试") from exc
    if state == "SUCCESS":
        # The worker publishes its receipt before returning to Celery.
        completed = preview_jobs.completed_take(project_id, scene.id, job_id, payload["scene_signature"])
        return completed or {"status": "failed", "error": "找不到与本次任务匹配的试拍记录"}
    if state in {"FAILURE", "REVOKED"}:
        from src.services.local_previews import TrialVideoRejected
        if job:
            # A worker can claim the receipt while the remote result is read.
            # Never release a live local render based on that older snapshot.
            preview_jobs.finish(project_id, scene.id, job_id, "failed", queued_only=job["state"] == "queued")
            latest = preview_jobs.current_job(project_id, scene.id)
            if latest.get("job_id") == job_id and latest.get("state") == "running":
                return {"status": "running"}
            completed = preview_jobs.completed_take(project_id, scene.id, job_id, payload["scene_signature"])
            if completed:
                return completed
        return {"status": "failed", "error": str(error)[:500] or "预览生成失败",
                "take_rejected": isinstance(error, TrialVideoRejected)}
    return {"status": "running" if state in {"STARTED", "PROGRESS"} or job.get("state") == "running" else "queued"}


def _video_version_signature(path: Path) -> str | None:
    """Return a cheap version marker for invalidating media-based reviews."""
    try:
        stat = path.stat()
    except OSError:
        return None
    return f"{path.resolve()}:{stat.st_size}:{stat.st_mtime_ns}"


def _record_baseline_comparison(project_id: int, report: dict) -> dict:
    report["history_summary"] = BaselineComparisonHistoryStore(project_id).record(report)
    return report


def _delivery_evidence_snapshot(project_id: int) -> dict:
    path = storage_manager.get_project_path(project_id) / "reviews" / "production_readiness_latest.json"
    if not path.is_file():
        return {"status": "missing", "path": str(path)}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return {"status": "invalid", "path": str(path)}
    readiness = payload.get("readiness") if isinstance(payload, dict) else None
    video_engine = readiness.get("video_engine") if isinstance(readiness, dict) else None
    valid = (
        isinstance(payload, dict)
        and payload.get("kind") == "production_readiness_snapshot"
        and payload.get("project_id") == project_id
        and isinstance(readiness, dict)
        and readiness.get("status") == "ready"
        and isinstance(video_engine, dict)
        and video_engine.get("status") == "ready_for_production_video_test"
    )
    return {
        "status": "ready" if valid else "invalid",
        "path": str(path),
        "task_record_id": payload.get("task_record_id") if isinstance(payload, dict) else None,
        "captured_at": payload.get("captured_at") if isinstance(payload, dict) else None,
    }


def _accepted_video_evidence_error(report: dict) -> str | None:
    """Check that final-video evidence fields describe the same media bytes."""
    evidence = report.get("generation_run_evidence")
    if not isinstance(evidence, dict):
        return None
    accepted_hash = evidence.get("accepted_video_sha256")
    if accepted_hash is None:
        return None
    if (not isinstance(accepted_hash, str) or len(accepted_hash) != 64
            or any(c not in "0123456789abcdef" for c in accepted_hash)):
        return "accepted video evidence has an invalid SHA-256"
    final_review = report.get("final_video_review")
    if report.get("video_sha256") != accepted_hash or (
        isinstance(final_review, dict) and final_review.get("video_sha256") != accepted_hash
    ):
        return "accepted video evidence does not match the report video hash"
    if report.get("error") or report.get("status") != "passed":
        return "accepted video evidence conflicts with a failed review"
    if "final_video_review" in report:
        error = normalized_review_error(final_review)
        if error:
            return error
    path_value = (
        final_review.get("path") if isinstance(final_review, dict) else None
    ) or report.get("promoted_path") or report.get("path")
    if path_value:
        try:
            path = Path(path_value)
            if not path.is_file() or file_hash(path) != accepted_hash:
                return "accepted video evidence does not match the current media file"
        except (OSError, ValueError, TypeError):
            return "accepted video evidence cannot verify the current media file"
    return None


def _unavailable_review(path: Path, error: str) -> dict:
    return {"status": "review_unavailable", "error": error, "report_path": str(path),
            "evidence": {"passed": False}}


class SeedDanceBaselineRequest(BaseModel):
    baseline_path: str
    candidate_path: Optional[str] = None


class ProductionOptions(BaseModel):
    """Per-run video engine overrides; omitted fields keep environment defaults."""
    provider: Optional[str] = None
    request_mode: Optional[str] = None
    multi_shot: Optional[bool] = None
    sequence_level_multi_shot: Optional[bool] = None
    native_audio: Optional[bool] = None
    draft: Optional[bool] = None
    draft_task_id: Optional[str] = None
    model: Optional[str] = None
    resolution: Optional[str] = None
    output_format: Optional[str] = None
    return_last_frame: Optional[bool] = None
    camera_fixed: Optional[bool] = None
    watermark: Optional[bool] = None
    duration_seconds: Optional[float] = None
    video_render_mode: Optional[str] = None
    add_bgm: bool = False
    bgm_path: Optional[str] = None
    bgm_volume: float = Field(0.3, ge=0.0, le=1.0)


class TopicBriefRequest(BaseModel):
    audience: str = Field(..., min_length=2, max_length=240)
    platform: str = Field(..., min_length=2, max_length=240)
    genre: str = Field(..., min_length=2, max_length=240)
    hook_type: str = Field(..., min_length=2, max_length=240)
    region: str = Field(..., min_length=2, max_length=240)
    policy_notes: str = Field("", max_length=240)


class MarketSignalsRequest(BaseModel):
    comparables: list[dict | str] = Field(..., min_length=1, max_length=12)
    differentiation: str = Field("", max_length=500)
    success_metric: str = Field("", max_length=500)
    notes: str = Field("", max_length=500)


def _normalized_production_options(options: ProductionOptions) -> dict:
    """Validate and normalize per-run controls before reserving a task."""
    if options.video_render_mode is not None:
        raise HTTPException(status_code=422, detail="video_render_mode is not supported for production; use the local preview endpoint for trial renders")
    request_mode = options.request_mode.strip().lower() if isinstance(options.request_mode, str) else options.request_mode
    resolution = options.resolution.strip().lower() if isinstance(options.resolution, str) else options.resolution
    output_format = options.output_format.strip().lower() if isinstance(options.output_format, str) else options.output_format
    valid_modes = {
        "reference", "reference_to_video", "auto", "multi_shot", "seedance_2_5", "2.5",
        "first_frame", "first_last_frame", "edit", "extend",
    }
    if request_mode is not None and request_mode not in valid_modes:
        raise HTTPException(
            status_code=422,
            detail=(
                "request_mode must be one of reference, reference_to_video, auto, multi_shot, "
                "seedance_2_5, 2.5, first_frame, first_last_frame, edit, or extend"
            ),
        )
    if resolution is not None and resolution not in {"480p", "720p", "1080p", "4k"}:
        raise HTTPException(status_code=422, detail="resolution must be one of 480p, 720p, 1080p, or 4k")
    configured_provider = (
        options.provider.strip().lower()
        if isinstance(options.provider, str) and options.provider.strip()
        else str(os.getenv("GENERATION_PROVIDER") or getattr(settings, "GENERATION_PROVIDER", "") or "").strip().lower()
    )
    configured_model = _seedance_model(model=options.model).strip().lower()
    if configured_provider == "local_omni":
        from src.services.local_omni_provider import check_omni_options
        from src.services.generation_provider import GenerationProviderError

        try:
            check_omni_options(model=options.model, mode=request_mode, resolution=resolution,
                               output_format=output_format, duration=options.duration_seconds)
        except GenerationProviderError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if any((options.multi_shot, options.sequence_level_multi_shot, options.draft,
                options.draft_task_id, options.camera_fixed, options.watermark, options.return_last_frame)):
            raise HTTPException(status_code=422, detail="local_omni supports single first-frame shots only")
    configured_endpoint = str(
        os.getenv("SEEDANCE_ENDPOINT")
        or getattr(settings, "SEEDANCE_ENDPOINT", "")
        or ""
    ).strip()
    native_ark = _seedance_api_format(configured_endpoint) in {
        "ark", "ark_v3", "volcengine", "volcengine_v3",
    }
    if configured_provider == "seedance_api" and native_ark:
        supported_resolutions = _seedance_supported_resolutions(configured_model)
        if resolution is not None and resolution not in supported_resolutions:
            limit_hint = " Native Seedance 2.5 supports up to 1080p." if _seedance_model_is_25(configured_model) else ""
            raise HTTPException(
                status_code=422,
                detail=(
                    f"{configured_model} does not support {resolution}; use one of "
                    f"{', '.join(sorted(supported_resolutions))}.{limit_hint}"
                ),
            )
        if (
            request_mode in {"edit", "extend"}
            and _seedance_model_is_10(configured_model)
        ):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Native Seedance model {configured_model} does not support "
                    f"{request_mode} tasks; use Seedance 2.0 or 2.5."
                ),
            )
        if request_mode == "auto" and not _seedance_model_is_25(configured_model):
            raise HTTPException(
                status_code=422,
                detail="Native Seedance omni_reference_task_type=auto requires Seedance 2.5.",
            )
        if request_mode == "first_frame" and not (
            _seedance_model_is_10(configured_model) or _seedance_model_is_25(configured_model)
        ):
            raise HTTPException(
                status_code=422,
                detail="Native Seedance explicit first_frame mode requires Seedance 1.0 or 2.5.",
            )
        if request_mode == "first_last_frame" and not _seedance_model_supports_first_last_frame(configured_model):
            raise HTTPException(
                status_code=422,
                detail=f"Native Seedance first_last_frame mode is not supported by {configured_model}.",
            )
        if (
            request_mode in {"first_frame", "first_last_frame"}
            and _seedance_model_is_25(configured_model)
            and not options.draft
        ):
            raise HTTPException(
                status_code=422,
                detail="Seedance 2.5 first_frame/first_last_frame mode requires draft=true; promote the Draft task for final output.",
            )
        if options.duration_seconds is not None:
            minimum_duration, maximum_duration = _seedance_duration_bounds(configured_model, request_mode)
            if not minimum_duration <= options.duration_seconds <= maximum_duration:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"{configured_model} duration must be between "
                        f"{minimum_duration} and {maximum_duration} seconds."
                    ),
                    )
            if (
                _seedance_model_is_25(configured_model)
                and request_mode in {"edit", "extend"}
            ):
                raise HTTPException(
                    status_code=422,
                    detail="Native Seedance 2.5 edit/extend tasks require automatic duration (-1); clear duration_seconds.",
                )
    if (
        resolution == "4k"
        and configured_provider == "seedance_api"
        and native_ark
        and _seedance_model_is_25(configured_model)
    ):
        raise HTTPException(
            status_code=422,
            detail="Seedance 2.5 native Ark supports up to 1080p; use 1080p or configure a 2.0/compatible 4K provider.",
        )
    if (
        output_format == "mov"
        and configured_provider == "seedance_api"
        and native_ark
        and not _seedance_model_is_25(configured_model)
    ):
        raise HTTPException(
            status_code=422,
            detail="Native Ark MOV output requires Seedance 2.5; use MP4 for Seedance 2.0/1.0.",
        )
    if (
        (options.draft or options.draft_task_id)
        and configured_provider == "seedance_api"
        and native_ark
        and not _seedance_model_is_25(configured_model)
    ):
        raise HTTPException(
            status_code=422,
            detail="Native Ark Draft generation and promotion require Seedance 2.5; choose a 2.5 model.",
        )
    if output_format is not None and output_format not in {"mp4", "mov"}:
        raise HTTPException(status_code=422, detail="output_format must be mp4 or mov")
    if options.duration_seconds is not None and not 1 <= options.duration_seconds <= 30:
        raise HTTPException(status_code=422, detail="duration_seconds must be between 1 and 30")
    if options.multi_shot and request_mode in {"edit", "extend"}:
        raise HTTPException(status_code=422, detail="multi_shot cannot be combined with edit or extend mode")
    if options.sequence_level_multi_shot and not (options.multi_shot or request_mode in {"multi_shot", "seedance_2_5", "2.5"}):
        raise HTTPException(status_code=422, detail="sequence_level_multi_shot requires multi_shot mode")
    if options.sequence_level_multi_shot and request_mode in {"edit", "extend"}:
        raise HTTPException(status_code=422, detail="sequence_level_multi_shot cannot be combined with edit or extend mode")
    if options.draft and options.draft_task_id:
        raise HTTPException(status_code=422, detail="draft and draft_task_id cannot be used together")
    return {
        "resolution": resolution,
        "output_format": output_format,
        "return_last_frame": options.return_last_frame,
        "camera_fixed": options.camera_fixed,
        "watermark": options.watermark,
        "duration_seconds": options.duration_seconds,
        "sequence_level_multi_shot": options.sequence_level_multi_shot,
    }


def _draft_expired(created_at: object, expires_at: object = None, *, now: datetime | None = None) -> bool:
    """Seedance Draft tasks are promotable for seven days after creation."""
    def parse_time(raw: object) -> datetime | None:
        if isinstance(raw, (int, float)):
            return datetime.fromtimestamp(float(raw), tz=timezone.utc)
        if not isinstance(raw, str):
            return None
        try:
            value = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    reference = now or datetime.now(timezone.utc)
    explicit_expiry = parse_time(expires_at)
    if explicit_expiry is not None:
        return reference >= explicit_expiry
    value = parse_time(created_at)
    if value is None:
        return False
    return reference - value > timedelta(days=7)


@router.post("/workflow-profile/freeze", response_model=WorkflowProfileResponse)
def freeze_workflow_profile(
    request: WorkflowProfileFreezeRequest,
    current_user=Depends(get_current_user),
):
    try:
        profile = ProductionWorkflowProfileService(request.provider).freeze_profile(
            capabilities=request.capabilities,
            notes=request.notes or "",
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    clear_production_readiness_cache()
    return WorkflowProfileResponse(status=profile["status"], profile=profile)


def _production_error_status(message: str) -> int:
    if "正在制作" in message or "IN_PRODUCTION" in message:
        return status.HTTP_409_CONFLICT
    if (
        "Production video engine is not ready" in message
        or "Short-drama production requires" in message
        or "项目不存在" in message
        or "项目没有分镜" in message
        or "分镜不存在" in message
        or "不支持的返工动作" in message
        or "返工需要" in message
        or "workflow profile" in message
        or "workflow_profile" in message
        or "生产 workflow profile" in message
        or "请先" in message
        or "短剧" in message
        or "not ready" in message
    ):
        return status.HTTP_400_BAD_REQUEST
    return status.HTTP_500_INTERNAL_SERVER_ERROR


def _baseline_video(project_id: int, path: str | None) -> Path:
    root = Path(storage_manager.base_path).resolve() / "projects" / str(project_id)
    try:
        video = Path(path or "").resolve()
        if (
            video.is_relative_to(root)
            and video.suffix.lower() in {".mp4", ".mov", ".mkv", ".m4v", ".webm"}
            and video.is_file()
        ):
            return video
    except (OSError, ValueError, RuntimeError):
        pass
    raise HTTPException(400, "请使用当前项目内的视频文件，其他基线视频请直接上传")


@router.post("/{project_id}/seed-dance-baseline")
def compare_seed_dance_baseline(
    project_id: int,
    request: SeedDanceBaselineRequest,
    current_user=Depends(get_current_user),
    db_session: Session = Depends(get_db_session),
):
    from src.database.models import Project
    from src.services.generation_review import write_report
    from src.utils.storage import storage_manager

    project = db_session.query(Project).filter(Project.id == project_id, Project.user_id == current_user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    candidate = _baseline_video(project_id, request.candidate_path or project.final_video_path)
    baseline = _baseline_video(project_id, request.baseline_path)

    review_root = storage_manager.get_project_path(project_id) / "reviews"
    from scripts.compare_video_baseline import compare

    def run_comparison():
        report = compare(candidate, baseline, artifact_dir=review_root)
        report["candidate_video_path"] = str(candidate)
        report["baseline_video_path"] = str(baseline)
        report["candidate_signature"] = _video_version_signature(candidate)
        report["baseline_signature"] = _video_version_signature(baseline)
        report["candidate_sha256"] = file_hash(candidate)
        report["baseline_sha256"] = file_hash(baseline)
        _record_baseline_comparison(project_id, report)
        write_report(review_root / "seed_dance_baseline_comparison.json", report)
        return report

    # Video probing and frame comparisons are CPU/IO heavy; running them in the
    # event loop would stall progress polling and websocket updates.
    return run_comparison()


@router.post("/{project_id}/seed-dance-baseline/upload")
def upload_seed_dance_baseline(
    project_id: int,
    file: UploadFile = File(...),
    current_user=Depends(get_current_user),
    db_session: Session = Depends(get_db_session),
):
    from src.database.models import Project
    from src.services.generation_review import write_report
    from src.utils.storage import storage_manager
    from scripts.compare_video_baseline import compare

    project = db_session.query(Project).filter(Project.id == project_id, Project.user_id == current_user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    candidate = _baseline_video(project_id, project.final_video_path)

    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in {".mp4", ".mov", ".mkv", ".webm"}:
        raise HTTPException(status_code=400, detail="Baseline must be a video file")

    review_root = storage_manager.get_project_path(project_id) / "reviews"

    def store_and_compare():
        baseline_dir = review_root / "baselines"
        baseline_dir.mkdir(parents=True, exist_ok=True)
        baseline = baseline_dir / f"seed_dance_baseline{suffix}"
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{baseline.name}.", suffix=".tmp", dir=baseline_dir,
        )
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                shutil.copyfileobj(file.file, stream)
            if temporary_path.stat().st_size <= 0:
                raise HTTPException(status_code=400, detail="Baseline video is empty")
            os.replace(temporary_path, baseline)
        except BaseException:
            temporary_path.unlink(missing_ok=True)
            raise

        report = compare(candidate, baseline, artifact_dir=review_root)
        report["candidate_video_path"] = str(candidate)
        report["baseline_video_path"] = str(baseline)
        report["uploaded_baseline_path"] = str(baseline)
        report["candidate_signature"] = _video_version_signature(candidate)
        report["baseline_signature"] = _video_version_signature(baseline)
        report["candidate_sha256"] = file_hash(candidate)
        report["baseline_sha256"] = file_hash(baseline)
        _record_baseline_comparison(project_id, report)
        write_report(review_root / "seed_dance_baseline_comparison.json", report)
        return report

    return store_and_compare()



@router.get("/video-engine/preflight")
def get_video_engine_preflight(current_user=Depends(get_current_user)):
    from src.services.video_engine_preflight import preflight_production_video_engine
    return preflight_production_video_engine()


@router.get("/{project_id}/generation-review")
def get_generation_review(
    project_id: int,
    current_user=Depends(get_current_user),
    db_session: Session = Depends(get_db_session),
):
    return _build_generation_review(project_id, current_user, db_session)


def _build_generation_review(
    project_id: int,
    current_user,
    db_session: Session,
):
    import json
    from src.database.models import Project
    from src.utils.storage import storage_manager
    project = db_session.query(Project).filter(Project.id == project_id, Project.user_id == current_user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    root = storage_manager.get_project_path(project_id) / "reviews"
    reports = {}
    for path in sorted(root.glob("*.json")):
        if path.name == "human_decisions.json":
            continue
        try:
            reports[path.stem] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
            reports[path.stem] = _unavailable_review(path, f"Review report could not be read: {exc}")
    project_root = storage_manager.get_project_path(project_id)
    for path in sorted(project_root.rglob("*.quality.json")):
        relative = path.relative_to(project_root)
        # A render in progress may have a complete report but no approved
        # media yet. Its hidden staging files do not belong to the review.
        if any(part.startswith(".") for part in relative.parts):
            continue
        key = "quality_" + "_".join(relative.with_suffix("").parts)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or not payload:
                raise ValueError("Missing quality report contents")
            reports[key] = payload
        except (OSError, TypeError, ValueError):
            reports[key] = _unavailable_review(path, "Cannot read quality report")
    for key, report in reports.items():
        if not isinstance(report, dict):
            reports[key] = _unavailable_review(root / f"{key}.json", "Review report is not an object")
            continue
        evidence_error = _accepted_video_evidence_error(report)
        if evidence_error:
            report["status"] = "needs_review"
            report["error"] = evidence_error
            report["evidence"] = {"passed": False}
    invalidate_quality_reports_without_current_media(
        reports,
        sorted(getattr(project, "scenes", []) or [], key=lambda scene: scene.scene_number),
    )
    for path in sorted(project_root.rglob("*.sequence.json")):
        try:
            relative = path.relative_to(project_root)
            manifest_stem = relative.name.removesuffix(".sequence.json")
            key = "sequence_source_" + "_".join((*relative.parts[:-1], manifest_stem))
            reports[key] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError):
            logger.warning("Cannot read sequence manifest: {}", path)
    final_video_path = getattr(project, "final_video_path", None)
    if final_video_path:
        composition_report_path = Path(final_video_path).with_suffix(".composition_review.json")
        try:
            if composition_report_path.is_file():
                reports["final_composition"] = json.loads(composition_report_path.read_text(encoding="utf-8"))
                if not isinstance(reports["final_composition"], dict):
                    raise ValueError("Composition report is not an object")
            else:
                # A final file without its matching review is not auditable.
                # Keep this synthetic report in the response so every delivery
                # surface fails closed instead of treating missing evidence as
                # an implicit pass.
                reports["final_composition"] = {
                    "kind": "final_composition",
                    "status": "needs_review",
                    "video_path": str(final_video_path),
                    "error": "Final composition review evidence is missing.",
                }
        except (OSError, TypeError, ValueError):
            logger.warning("Cannot read composition quality report: {}", composition_report_path)
            reports["final_composition"] = {
                "kind": "final_composition",
                "status": "needs_review",
                "video_path": str(final_video_path),
                "error": "Final composition review evidence could not be read.",
            }
    from src.tasks.review_tasks import (
        _character_asset_evidence,
        _image_generation_contract_evidence,
        _production_control_asset_evidence,
        current_story,
        generation_signature,
        validate_generation_review_coverage,
        validate_generation_review_evidence,
        validate_story_review_coverage,
    )
    from src.tasks.composition_tasks import composition_input_signature
    from src.services.task_recovery import load_production_video_options
    from src.services.generation_review import fingerprint, write_report
    audit_scenes = sorted(getattr(project, "scenes", []) or [], key=lambda scene: scene.scene_number)
    from src.services.controlled_video_review import input_evidence
    audit_input_hash = fingerprint({
        "motion_evidence": input_evidence(audit_scenes),
        "project_id": project_id,
        # Quality reports are evidence of both the media and the gate policy
        # that evaluated it. Changing a threshold must invalidate old audits.
        "quality_gates": ProductionWorkflowProfileService()._current_quality_gates(),
        # Character identity references are also review inputs; changing a
        # frozen pack must invalidate every dependent audit, not only the
        # generation report.
        "character_assets": _character_asset_evidence(project),
        "image_generation_contracts": _image_generation_contract_evidence(audit_scenes),
        "production_controls": _production_control_asset_evidence(project),
        "scenes": [
            {
                "scene_number": scene.scene_number,
                "visual_description": getattr(scene, "visual_description", None),
                "dialogue": getattr(scene, "dialogue", None),
                "character_name": getattr(scene, "character_name", None),
                "location": getattr(scene, "location", None),
                "audio_duration": getattr(scene, "audio_duration", None),
                "image_signature": _video_version_signature(Path(scene.image_path)) if getattr(scene, "image_path", None) else None,
                "video_signature": _video_version_signature(Path(scene.video_path)) if getattr(scene, "video_path", None) else None,
            }
            for scene in audit_scenes
        ],
    })
    persisted_audits: set[str] = set()

    def audit_with_reuse(name, compute):
        existing = reports.get(name)
        if (
            isinstance(existing, dict)
            and existing.get("input_hash") == audit_input_hash
            and existing.get("evidence_schema_version") == 1
        ):
            # Polling the review endpoint must not rerun the same audits or
            # rewrite identical evidence files while the inputs are unchanged.
            persisted_audits.add(name)
            return existing
        report = compute().to_dict()
        if report.get("status") != "not_applicable":
            report["input_hash"] = audit_input_hash
            report["evidence_schema_version"] = 1
            reports[name] = report
            write_report(root / f"{name}.json", report)
            persisted_audits.add(name)
        return report

    audit_with_reuse(
        "continuity_audit",
        lambda: ContinuityAuditService().audit(project, getattr(project, "scenes", []) or []),
    )
    audit_with_reuse(
        "rhythm_audit",
        lambda: RhythmAuditService().audit(project, getattr(project, "scenes", []) or []),
    )
    audit_with_reuse(
        "episode_style_consistency",
        lambda: EpisodeStyleConsistencyService().audit(project, audit_scenes),
    )
    audit_with_reuse(
        "character_identity_consistency",
        lambda: CharacterIdentityConsistencyService().audit(audit_scenes, reports),
    )
    audit_with_reuse(
        "dialogue_delivery_audit",
        lambda: DialogueDeliveryAuditService().audit(audit_scenes),
    )
    audit_with_reuse(
        "generation_context_audit",
        lambda: GenerationContextAuditService().audit(audit_scenes, reports),
    )
    audit_with_reuse(
        "atomic_video_motion_audit",
        lambda: AtomicVideoMotionAuditService().audit(audit_scenes),
    )
    audit_with_reuse(
        "first_frame_consistency_audit",
        lambda: FirstFrameConsistencyAuditService().audit(audit_scenes),
    )
    existing_story_room = reports.get("story_room_quality")
    if (
        isinstance(existing_story_room, dict)
        and existing_story_room.get("input_hash") == audit_input_hash
        and existing_story_room.get("evidence_schema_version") == 1
    ):
        story_room_report = existing_story_room
    else:
        story_room_report = StoryRoomQualityService().evaluate(project, audit_scenes).to_dict()
        # The readiness gate owns story-room rewrite actions. Keep the report
        # for reproducibility, but do not enqueue the same actions a second
        # time in the media-generation repair queue.
        story_room_report["repair_queue"] = []
        story_room_report["input_hash"] = audit_input_hash
        story_room_report["evidence_schema_version"] = 1
        reports["story_room_quality"] = story_room_report
        write_report(root / "story_room_quality.json", story_room_report)
    for audit_key in (
        "continuity_audit",
        "rhythm_audit",
        "episode_style_consistency",
        "character_identity_consistency",
        "dialogue_delivery_audit",
        "generation_context_audit",
        "atomic_video_motion_audit",
        "first_frame_consistency_audit",
    ):
        if audit_key in persisted_audits:
            continue
        audit_report = reports.get(audit_key)
        if isinstance(audit_report, dict):
            audit_report["input_hash"] = audit_input_hash
            audit_report["evidence_schema_version"] = 1
            write_report(root / f"{audit_key}.json", audit_report)
    content_safety_report = ContentSafetyAuditService().audit(project, audit_scenes)
    reports["content_safety"] = content_safety_report
    write_report(root / "content_safety.json", content_safety_report)
    human_decisions = HumanReviewStore(project_id).apply(reports)
    for name in ("production_story", "generation"):
        report = reports.get(name)
        if report and report.get("status") == "passed":
            try:
                scenes = sorted(project.scenes, key=lambda scene: scene.scene_number)
                expected = fingerprint(current_story(project, scenes)) if name == "production_story" else generation_signature(project, scenes)
                if report.get("input_hash") != expected:
                    report["status"] = "stale"
            except (OSError, TypeError, ValueError):
                report["status"] = "stale"
    story_report = reports.get("production_story")
    if isinstance(story_report, dict) and story_report.get("status") == "passed":
        coverage = validate_story_review_coverage(story_report, audit_scenes)
        story_report["scene_coverage"] = coverage
        if not coverage["passed"]:
            story_report["status"] = "needs_review"
            story_report["error"] = (
                "Story review does not cover every scene: "
                f"missing={coverage['missing']}, duplicate={coverage['duplicate']}, "
                f"unexpected={coverage['unexpected']}"
            )
    generation_report = reports.get("generation")
    if isinstance(generation_report, dict) and generation_report.get("status") == "passed":
        coverage = validate_generation_review_coverage(generation_report, audit_scenes)
        generation_report["scene_coverage"] = coverage
        if not coverage["passed"]:
            generation_report["status"] = "needs_review"
            generation_report["error"] = (
                "Generation review does not cover every scene: "
                f"missing={coverage['missing']}, duplicate={coverage['duplicate']}, "
                f"unexpected={coverage['unexpected']}, not_passed={coverage['not_passed']}"
            )
        evidence = validate_generation_review_evidence(generation_report, audit_scenes)
        generation_report["evidence"] = evidence
        if not evidence["passed"]:
            generation_report["status"] = "needs_review"
            generation_report["error"] = (
                "Generation review evidence is missing or stale: "
                f"missing={evidence['missing']}, invalid={evidence['invalid']}"
            )
    baseline_report = reports.get("seed_dance_baseline_comparison")
    if isinstance(baseline_report, dict):
        baseline_report["history_summary"] = BaselineComparisonHistoryStore(project_id).summary()
    if isinstance(baseline_report, dict) and baseline_report.get("status") == "passed":
        candidate_path = Path(
            baseline_report.get("candidate_video_path")
            or getattr(project, "final_video_path", None)
            or ""
        )
        baseline_path = Path(baseline_report.get("baseline_video_path") or "")
        active_candidate = str(getattr(project, "final_video_path", None) or "")
        report_evidence_invalid = not baseline_gates_passed(baseline_report)
        if (
            report_evidence_invalid
            or not active_candidate
            or str(candidate_path.resolve()) != str(Path(active_candidate).resolve())
            or not candidate_path.is_file() or not baseline_path.is_file()
            or not baseline_report.get("candidate_signature")
            or _video_version_signature(candidate_path) != baseline_report.get("candidate_signature")
            or not baseline_report.get("baseline_signature")
            or _video_version_signature(baseline_path) != baseline_report.get("baseline_signature")
            or not baseline_report.get("candidate_sha256")
            or file_hash(candidate_path) != baseline_report.get("candidate_sha256")
            or not baseline_report.get("baseline_sha256")
            or file_hash(baseline_path) != baseline_report.get("baseline_sha256")
        ):
            baseline_report["status"] = "stale"
    final_composition = reports.get("final_composition")
    manual_final_approval = (
        isinstance(final_composition, dict)
        and final_composition.get("status") in {"needs_review", "review_unavailable"}
        and isinstance(final_composition.get("human_decision"), dict)
        and final_composition["human_decision"].get("decision") == "approved"
    )
    if isinstance(final_composition, dict) and (
        final_composition.get("status") == "passed" or manual_final_approval
    ):
        active_final_path = Path(getattr(project, "final_video_path", None) or "")
        reviewed_final_path = Path(final_composition.get("video_path") or "")
        final_technical_metrics = final_composition.get("final_technical_metrics")
        production_options = load_production_video_options(project_id) or {}
        expected_composition_input = composition_input_signature(
            project,
            audit_scenes,
            add_bgm=bool(production_options.get("add_bgm")),
            bgm_path=production_options.get("bgm_path"),
            bgm_volume=float(production_options.get("bgm_volume", 0.3)),
        )
        if (
            not active_final_path.is_file()
            or not isinstance(final_technical_metrics, dict)
            or final_technical_metrics.get("status") != "available"
            or final_technical_metrics.get("temporal_sample_evidence") != "sufficient"
            or not final_composition.get("video_signature")
            or not isinstance(final_composition.get("video_sha256"), str)
            or final_composition.get("video_sha256") != file_hash(active_final_path)
            or final_composition.get("composition_input_signature") != expected_composition_input
            or str(reviewed_final_path.resolve()) != str(active_final_path.resolve())
            or _video_version_signature(active_final_path) != final_composition.get("video_signature")
        ):
            final_composition["status"] = "stale"
    summary = _generation_review_summary(reports, repair_output=root)
    summary["repair_cycles"] = RepairCycleStore(project_id).recent(5)
    return {"project_id": project_id, "reports": reports, "summary": summary, "human_decisions": human_decisions}


@router.post("/{project_id}/human-review")
def record_human_review(
    project_id: int,
    request: HumanReviewDecisionRequest,
    current_user=Depends(get_current_user),
    db_session: Session = Depends(get_db_session),
):
    project = db_session.query(Project).filter(Project.id == project_id, Project.user_id == current_user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    review = _build_generation_review(project_id, current_user, db_session)
    report = review["reports"].get(request.report_key)
    if not isinstance(report, dict):
        raise HTTPException(status_code=404, detail="审核报告不存在")
    try:
        decision = HumanReviewStore(project_id).record(
            request.report_key,
            request.decision,
            request.note,
            report,
            getattr(current_user, "id", None),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"project_id": project_id, "decision": decision}


@router.post("/{project_id}/delivery-package")
def create_delivery_package(
    project_id: int,
    current_user=Depends(get_current_user),
    db_session: Session = Depends(get_db_session),
):
    """Export the approved final video together with reproducible QA evidence."""
    from src.utils.storage import storage_manager

    project = db_session.query(Project).filter(Project.id == project_id, Project.user_id == current_user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    readiness_snapshot = storage_manager.get_project_path(project_id) / "reviews" / "production_readiness_latest.json"
    if not readiness_snapshot.is_file():
        raise HTTPException(
            status_code=409,
            detail="Production readiness snapshot is missing; run a production task through the readiness gate before delivery",
        )
    review = _build_generation_review(project_id, current_user, db_session)
    try:
        # Packaging copies and hashes the whole delivery set.
        return build_delivery_package(
            project,
            storage_manager.get_project_path(project_id),
            review["reports"],
            review["summary"],
        )
    except DeliveryPackageError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/{project_id}/delivery-package/verify")
def verify_project_delivery_package(
    project_id: int,
    current_user=Depends(get_current_user),
    db_session: Session = Depends(get_db_session),
):
    """Verify the published delivery ZIP and its embedded evidence hashes."""
    from src.utils.storage import storage_manager

    project = db_session.query(Project).filter(Project.id == project_id, Project.user_id == current_user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    package_path = storage_manager.get_project_path(project_id) / "delivery" / "delivery_package.zip"
    result = verify_delivery_package(package_path)
    if result.get("status") != "passed":
        raise HTTPException(status_code=409, detail=result)
    return result


@router.get("/{project_id}/platform-export-presets")
def list_platform_export_presets(project_id: int, current_user=Depends(get_current_user), db_session: Session = Depends(get_db_session)):
    project = db_session.query(Project).filter(Project.id == project_id, Project.user_id == current_user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    return {"presets": [{"id": key, **value} for key, value in PLATFORM_EXPORT_PRESETS.items()]}


@router.post("/{project_id}/platform-export/{preset}")
def create_platform_export(
    project_id: int,
    preset: str,
    current_user=Depends(get_current_user),
    db_session: Session = Depends(get_db_session),
):
    from src.utils.storage import storage_manager

    project = db_session.query(Project).filter(Project.id == project_id, Project.user_id == current_user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    review = _build_generation_review(project_id, current_user, db_session)
    if review["summary"].get("status") != "ready":
        raise HTTPException(status_code=409, detail="质量审核尚未 ready，不能导出平台版本")
    try:
        # Platform exports re-encode or remux a full episode; keep the event
        # loop free for progress polling while ffmpeg runs.
        return export_platform_video(
            project.final_video_path,
            storage_manager.get_project_path(project_id),
            preset,
            approval_report=review["reports"].get("final_composition"),
        )
    except PlatformExportError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/{project_id}/topic-brief")
def get_topic_brief(project_id: int, current_user=Depends(get_current_user), db_session: Session = Depends(get_db_session)):
    project = db_session.query(Project).filter(Project.id == project_id, Project.user_id == current_user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    return TopicBriefService().check(project_id)


@router.put("/{project_id}/topic-brief")
def update_topic_brief(
    project_id: int,
    request: TopicBriefRequest,
    current_user=Depends(get_current_user),
    db_session: Session = Depends(get_db_session),
):
    project = db_session.query(Project).filter(Project.id == project_id, Project.user_id == current_user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    if project.status == ProjectStatus.IN_PRODUCTION:
        raise HTTPException(status_code=409, detail="项目正在制作，不能修改选题定位")
    try:
        return TopicBriefService().save(project_id, request.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/{project_id}/topic-brief/market-signals")
def get_market_signals(project_id: int, current_user=Depends(get_current_user), db_session: Session = Depends(get_db_session)):
    project = db_session.query(Project).filter(Project.id == project_id, Project.user_id == current_user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    return TopicBriefService().market_score(project_id)


@router.put("/{project_id}/topic-brief/market-signals")
def update_market_signals(
    project_id: int,
    request: MarketSignalsRequest,
    current_user=Depends(get_current_user),
    db_session: Session = Depends(get_db_session),
):
    project = db_session.query(Project).filter(Project.id == project_id, Project.user_id == current_user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    if project.status == ProjectStatus.IN_PRODUCTION:
        raise HTTPException(status_code=409, detail="项目正在制作，不能修改市场证据")
    try:
        return TopicBriefService().save_market_signals(project_id, request.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/{project_id}/production-readiness")
def get_production_readiness(
    project_id: int,
    include_engine_preflight: bool = Query(True, description="是否执行视频引擎预检"),
    provider_override: Optional[str] = Query(None, description="本次生产使用的视频 provider 覆盖"),
    model_override: Optional[str] = Query(None, description="本次生产使用的 Seedance 模型覆盖"),
    request_mode_override: Optional[str] = Query(None, description="本次生产使用的视频任务模式覆盖"),
    resolution_override: Optional[str] = Query(None, description="本次生产使用的输出分辨率覆盖"),
    output_format_override: Optional[str] = Query(None, description="本次生产使用的输出格式覆盖"),
    duration_override: Optional[float] = Query(None, description="本次生产使用的时长覆盖"),
    current_user=Depends(get_current_user),
    db_session: Session = Depends(get_db_session),
):
    from src.database.models import Project

    project = db_session.query(Project).filter(Project.id == project_id, Project.user_id == current_user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    readiness_kwargs = {"include_engine_preflight": include_engine_preflight}
    if provider_override and provider_override.strip():
        readiness_kwargs["provider_override"] = provider_override.strip().lower()
    if model_override and model_override.strip():
        readiness_kwargs["model_override"] = model_override.strip()
    if request_mode_override and request_mode_override.strip():
        readiness_kwargs["request_mode_override"] = request_mode_override.strip().lower()
    if resolution_override and resolution_override.strip():
        readiness_kwargs["resolution_override"] = resolution_override.strip().lower()
    if output_format_override and output_format_override.strip():
        readiness_kwargs["output_format_override"] = output_format_override.strip().lower()
    if duration_override is not None:
        readiness_kwargs["duration_override"] = duration_override
    def build_report():
        report = get_cached_production_readiness(
            db_session,
            project_id,
            project_version=(
                project.updated_at.isoformat()
                if getattr(project, "updated_at", None)
                else ""
            ),
            **readiness_kwargs,
        )
        report["delivery_evidence"] = _delivery_evidence_snapshot(project_id)
        return report

    # Readiness reads workflow files, hashes media, and may probe the local
    # reviewer or ComfyUI. Keep that blocking work off the event loop so status
    # and websocket traffic stay responsive while the checklist runs.
    return build_report()


@router.post("/{project_id}/approve-story-room", response_model=StoryRoomApprovalResponse)
def approve_story_room(
    project_id: int,
    request: StoryRoomApprovalRequest,
    current_user=Depends(get_current_user),
    db_session: Session = Depends(get_db_session),
):
    """Freeze a passing story-room decision against the current script snapshot."""
    project = db_session.query(Project).filter(Project.id == project_id, Project.user_id == current_user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    if project.status == ProjectStatus.IN_PRODUCTION:
        raise HTTPException(status_code=409, detail="项目正在制作，不能修改故事房审批")
    scenes = (
        db_session.query(Scene)
        .filter(Scene.project_id == project_id)
        .order_by(Scene.scene_number)
        .all()
    )
    try:
        approval = StoryRoomQualityService().freeze_approval(
            project,
            scenes,
            notes=request.notes or "",
            reviewer=str(getattr(current_user, "username", "operator") or "operator"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return StoryRoomApprovalResponse(project_id=project_id, status="approved", approval=approval)


@router.post("/{project_id}/freeze-spatial-plan", response_model=SpatialAssetPackResponse)
def freeze_spatial_plan(
    project_id: int,
    request: SpatialAssetFreezeRequest,
    current_user=Depends(get_current_user),
    db_session: Session = Depends(get_db_session),
):
    from src.database.models import Project

    project = db_session.query(Project).filter(Project.id == project_id, Project.user_id == current_user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    scenes = (
        db_session.query(Scene)
        .filter(Scene.project_id == project_id)
        .order_by(Scene.scene_number)
        .all()
    )
    if not scenes:
        raise HTTPException(status_code=409, detail="请先生成分镜再冻结空间计划")
    characters = db_session.query(Character).filter(Character.project_id == project_id).all()
    asset_pack = SpatialControlAssetService().freeze_project_pack(
        project=project,
        scenes=scenes,
        characters=characters,
        notes=request.notes or "",
    )
    return SpatialAssetPackResponse(
        project_id=project_id,
        status=asset_pack["status"],
        asset_pack=asset_pack,
    )


@router.post("/{project_id}/freeze-continuity-assets", response_model=ContinuityAssetPackResponse)
def freeze_continuity_assets(
    project_id: int,
    request: ContinuityAssetFreezeRequest,
    current_user=Depends(get_current_user),
    db_session: Session = Depends(get_db_session),
):
    project = db_session.query(Project).filter(Project.id == project_id, Project.user_id == current_user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    scenes = (
        db_session.query(Scene)
        .filter(Scene.project_id == project_id)
        .order_by(Scene.scene_number)
        .all()
    )
    if not scenes:
        raise HTTPException(status_code=409, detail="请先生成分镜再冻结连续性资产")
    asset_pack = ContinuityAssetPackService().freeze_project_pack(project, scenes, notes=request.notes or "")
    return ContinuityAssetPackResponse(project_id=project_id, status=asset_pack["status"], asset_pack=asset_pack)


@router.post("/{project_id}/freeze-visual-style", response_model=VisualStyleAssetPackResponse)
def freeze_visual_style(
    project_id: int,
    request: VisualStyleFreezeRequest,
    current_user=Depends(get_current_user),
    db_session: Session = Depends(get_db_session),
):
    from src.database.models import Project

    project = db_session.query(Project).filter(Project.id == project_id, Project.user_id == current_user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    scenes = (
        db_session.query(Scene)
        .filter(Scene.project_id == project_id)
        .order_by(Scene.scene_number)
        .all()
    )
    if not scenes:
        raise HTTPException(status_code=409, detail="请先生成分镜再冻结视觉风格")
    asset_pack = VisualStyleAssetService().freeze_project_style(
        project=project,
        scenes=scenes,
        style_prompt=request.style_prompt,
        negative_prompt=request.negative_prompt,
        notes=request.notes or "",
    )
    return VisualStyleAssetPackResponse(
        project_id=project_id,
        status=asset_pack["status"],
        asset_pack=asset_pack,
    )


def _generation_review_summary(reports: dict, repair_output: Path | None = None) -> dict:
    action_items = []
    statuses = {name: _effective_review_status(report) for name, report in reports.items() if isinstance(report, dict)}
    invalid_quality = sorted(
        name for name, report in reports.items()
        if name.startswith("quality_") and isinstance(report, dict)
        and isinstance(report.get("evidence"), dict) and report["evidence"].get("passed") is False
    )
    if invalid_quality:
        action_items.append("Recheck missing or conflicting media evidence for " + ", ".join(invalid_quality))
    stale = sorted(name for name, status_value in statuses.items() if status_value == "stale")
    if stale:
        action_items.append("Story or media changed; rerun the stale reviews before composing.")

    complexity = reports.get("shot_complexity", {}) if isinstance(reports.get("shot_complexity"), dict) else {}
    complexity_summary = complexity.get("summary", {}) if isinstance(complexity.get("summary"), dict) else {}
    needs_split = int(complexity_summary.get("needs_split") or 0)
    warn = int(complexity_summary.get("warn") or 0)
    if needs_split:
        action_items.append("Split or simplify scenes marked needs_split in shot_complexity.json before GPU generation.")
    elif warn:
        action_items.append("Review warning scenes in shot_complexity.json; keep one action and static camera.")

    production_story = statuses.get("production_story")
    generation = statuses.get("generation")
    content_safety = statuses.get("content_safety", "not_applicable")
    baseline = statuses.get("seed_dance_baseline_comparison")
    baseline_report = reports.get("seed_dance_baseline_comparison")
    baseline_history = (
        baseline_report.get("history_summary", {})
        if isinstance(baseline_report, dict) and isinstance(baseline_report.get("history_summary"), dict)
        else {}
    )
    baseline_regression = bool(baseline_history.get("regression"))
    composition = statuses.get("final_composition")
    if production_story != "passed":
        action_items.append("Run production story review before generating final assets.")
    if generation != "passed":
        action_items.append("Run sampled-frame generation review before final composition.")
    if content_safety not in {"passed", "not_applicable"}:
        action_items.append("Complete content-safety review for flagged script/storyboard evidence before production.")
    if baseline != "passed":
        action_items.append("Run Seed Dance baseline comparison before claiming replacement quality.")
    if baseline_regression:
        action_items.append("Seed Dance baseline score regressed beyond tolerance; review the latest candidate before delivery.")
    if composition is not None and composition != "passed":
        action_items.append("Review the final composition quality gate before delivering the video.")
    continuity = statuses.get("continuity_audit")
    if continuity == "needs_review":
        action_items.append("Resolve hard adjacent-shot continuity conflicts before final composition.")
    elif continuity == "warn":
        action_items.append("Review adjacent-shot continuity warnings before delivery.")
    rhythm = statuses.get("rhythm_audit")
    if rhythm == "needs_review":
        action_items.append("Resolve episode rhythm and dialogue timing conflicts before final composition.")
    elif rhythm == "warn":
        action_items.append("Review episode rhythm warnings before delivery.")
    style_consistency = statuses.get("episode_style_consistency")
    if style_consistency == "needs_review":
        action_items.append("Resolve cross-shot visual style drift before final composition.")
    elif style_consistency == "warn":
        action_items.append("Review cross-shot visual style drift before delivery.")
    identity_consistency = statuses.get("character_identity_consistency")
    if identity_consistency == "needs_review":
        action_items.append("Resolve cross-shot character identity drift before final composition.")
    dialogue_delivery = statuses.get("dialogue_delivery_audit")
    if dialogue_delivery == "needs_review":
        action_items.append("Resolve dialogue audio and subtitle timing delivery issues before final composition.")
    generation_context = statuses.get("generation_context_audit")
    if generation_context == "needs_review":
        action_items.append("Resolve Provider generation-context drift before final composition.")
    atomic_motion = statuses.get("atomic_video_motion_audit")
    if atomic_motion == "needs_review":
        action_items.append("Resolve atomic clip motion, freeze, black-frame, or sharpness failures before composition.")
    first_frame = statuses.get("first_frame_consistency_audit")
    if first_frame == "needs_review":
        action_items.append("Resolve locked-keyframe to opening-frame drift before final composition.")

    boundary_reports = [
        report for report in reports.values()
        if isinstance(report, dict) and report.get("kind") == "sequence_boundary_continuity"
    ]
    boundary_failed = any(
        report.get("status") != "available"
        or int(report.get("severe_transition_count") or 0) > 0
        or int(report.get("severe_style_transition_count") or 0) > 0
        or int(report.get("geometry_mismatch_count") or 0) > 0
        or int(report.get("fps_mismatch_count") or 0) > 0
        or int(report.get("pixel_format_mismatch_count") or 0) > 0
        or int(report.get("audio_format_mismatch_count") or 0) > 0
        for report in boundary_reports
    )
    if boundary_failed:
        action_items.append("Resolve multi-shot sequence boundary continuity failures before delivery.")
    timeline_reports = [
        report for report in reports.values()
        if isinstance(report, dict) and report.get("kind") == "sequence_timeline_audit"
    ]
    timeline_failed = any(report.get("status") != "passed" for report in timeline_reports)
    if timeline_failed:
        action_items.append("Resolve multi-shot sequence timeline duration drift before delivery.")
    sequence_manifests = [
        report for report in reports.values()
        if isinstance(report, dict) and report.get("kind") == "sequence_source_manifest"
    ]
    sequence_manifest_failed = any(report.get("status") != "completed" for report in sequence_manifests)
    if sequence_manifest_failed:
        action_items.append("Resume or repair incomplete multi-shot sequence generation before delivery.")

    final_human_review_required = composition is not None
    final_human_review_decision = None
    if final_human_review_required:
        composition_report = reports.get("final_composition", {})
        human_decision = composition_report.get("human_decision")
        if isinstance(human_decision, dict):
            final_human_review_decision = human_decision.get("decision")
        if final_human_review_decision != "approved":
            action_items.append("Complete the final episode human review and approve it before delivery.")

    repair_queue = _repair_queue_summary(reports)
    if baseline_regression and not any(
        item.get("source_report") == "seed_dance_baseline_comparison"
        for item in repair_queue.get("manual_actions", [])
        if isinstance(item, dict)
    ):
        repair_queue["manual_actions"].append({
            "priority": "high",
            "stage": "review",
            "action": "manual_review",
            "execution": "manual",
            "source_report": "seed_dance_baseline_comparison",
            "reason": "The latest candidate score dropped beyond the configured Seed Dance baseline tolerance.",
            "recommendation": "Review the latest candidate against the baseline contact sheet before delivery or rerun the affected generation pass.",
        })
    repair_plan = build_repair_execution_plan(repair_output or Path("storage/validation"), repair_queue["items"])
    scorecard = build_generation_quality_scorecard(reports)
    if repair_queue["total"]:
        action_items.append(f"Repair queue has {repair_queue['total']} targeted actions from failed generation reports.")

    blocking = bool(
        invalid_quality or stale or needs_split or production_story != "passed" or generation != "passed"
        or content_safety not in {"passed", "not_applicable"}
        or baseline != "passed" or baseline_regression or (composition is not None and composition != "passed")
        or continuity == "needs_review"
        or rhythm == "needs_review"
        or style_consistency == "needs_review"
        or identity_consistency == "needs_review"
        or dialogue_delivery == "needs_review"
        or generation_context == "needs_review"
        or atomic_motion == "needs_review"
        or first_frame == "needs_review"
        or boundary_failed
        or timeline_failed
        or sequence_manifest_failed
        or (final_human_review_required and final_human_review_decision != "approved")
    )
    return {
        "status": "blocked" if blocking else "ready",
        "reports": statuses,
        "stale_reports": stale,
        "shot_complexity": {
            "status": complexity.get("status"),
            "needs_split": needs_split,
            "warn": warn,
        },
        "repair_queue": repair_queue,
        "repair_execution_plan": repair_plan,
        "sequence_boundary": {
            "status": "blocked" if boundary_failed else ("passed" if boundary_reports else "not_applicable"),
            "reports": len(boundary_reports),
        },
        "sequence_timeline": {
            "status": "blocked" if timeline_failed else ("passed" if timeline_reports else "not_applicable"),
            "reports": len(timeline_reports),
        },
        "sequence_source": {
            "status": "blocked" if sequence_manifest_failed else ("passed" if sequence_manifests else "not_applicable"),
            "reports": len(sequence_manifests),
        },
        "baseline_regression": baseline_regression,
        "quality_scorecard": scorecard,
        "action_items": action_items,
        "human_final_review_required": final_human_review_required,
        "human_final_review_status": (
            final_human_review_decision if final_human_review_required else "not_applicable"
        ),
        "human_approved_reports": sorted(
            name for name, report in reports.items()
            if isinstance(report, dict)
            and isinstance(report.get("human_decision"), dict)
            and report["human_decision"].get("decision") == "approved"
        ),
    }


def _effective_review_status(report: dict) -> str | None:
    status_value = report.get("status")
    # Story-room failures describe missing structural beats, not subjective
    # presentation preferences. A human may acknowledge them, but cannot
    # turn an incomplete story contract into a production-ready one.
    if report.get("kind") in {
        "story_room_quality",
        "seed_dance_baseline_comparison",
    } and status_value != "passed":
        return status_value
    if (
        report.get("kind") == "content_safety_audit"
        and isinstance(report.get("human_decision"), dict)
        and report["human_decision"].get("decision") == "approved"
    ):
        return "passed"
    # A human can resolve a subjective visual disagreement, but cannot waive
    # missing/stale per-scene evidence or incomplete coverage.
    for evidence_key in ("scene_coverage", "evidence"):
        evidence = report.get(evidence_key)
        if isinstance(evidence, dict) and evidence.get("passed") is False:
            return status_value
    decision = report.get("human_decision")
    if (
        status_value in {"needs_review", "review_unavailable"}
        and isinstance(decision, dict)
        and decision.get("decision") == "approved"
    ):
        return "passed"
    return status_value


def _repair_queue_summary(reports: dict) -> dict:
    items = []
    actions = {}
    execution = {"auto": 0, "setup_required": 0, "manual": 0}
    for name, report in reports.items():
        if not isinstance(report, dict):
            continue
        for item in report.get("repair_queue") or []:
            if not isinstance(item, dict):
                continue
            copied = dict(item)
            copied["source_report"] = name
            items.append(copied)
            action = copied.get("action") or "unknown"
            actions[action] = actions.get(action, 0) + 1
            mode = copied.get("execution") or "manual"
            execution[mode] = execution.get(mode, 0) + 1
    priority_rank = {"high": 0, "medium": 1, "low": 2}
    items.sort(key=lambda item: (priority_rank.get(item.get("priority"), 9), item.get("stage") or "", item.get("action") or ""))
    return {
        "total": len(items),
        "actions": actions,
        "execution": execution,
        "auto_actions": [item for item in items if item.get("execution") == "auto"][:10],
        "setup_required": [item for item in items if item.get("execution") == "setup_required"][:10],
        "manual_actions": [item for item in items if item.get("execution") not in {"auto", "setup_required"}][:10],
        "items": items[:20],
    }


@router.post("", response_model=ProjectResponse, status_code=status.HTTP_201_CREATED)
def create_project(
    project: ProjectCreate,
    current_user = Depends(get_current_user),
    db_session: Session = Depends(get_db_session)
):
    """
    创建新项目

    Args:
        project: 项目创建请求
        current_user: 当前用户
        db_session: 数据库会话

    Returns:
        创建的项目信息

    Raises:
        HTTPException: 创建失败时抛出
    """
    try:
        logger.info(f"创建项目: {project.name}")

        project_manager = ProjectManager(db_session)
        db_project = project_manager.create_project(
            name=project.name,
            description=project.description,
            theme=project.theme,
            outline=project.outline,
            user_id=current_user.id
        )

        logger.info(f"项目创建成功: id={db_project.id}, name={db_project.name}")
        return db_project

    except ValueError as e:
        logger.warning(f"项目创建失败（输入验证）: {e}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )
    except Exception as e:
        logger.error(f"项目创建失败: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="创建项目时发生错误"
        )


def _draft_evidence_status(project) -> dict:
    """Expose whether every scene has a current Seedance Draft to promote."""
    missing: list[int] = []
    expired: list[int] = []
    for scene in sorted(project.scenes or [], key=lambda item: item.scene_number):
        video_path = Path(scene.video_path) if scene.video_path else None
        provider_path = video_path.with_suffix(".provider.json") if video_path else None
        metadata = {}
        if provider_path and provider_path.is_file():
            try:
                loaded = json.loads(provider_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    metadata = loaded
            except (OSError, ValueError):
                metadata = {}
        try:
            current_hash = file_hash(video_path) if video_path and video_path.is_file() else None
        except (OSError, ValueError):
            current_hash = None
        valid = bool(
            metadata.get("provider_name") == "seedance_api"
            and metadata.get("requested_draft") is True
            and isinstance(metadata.get("provider_task_id"), str)
            and metadata.get("provider_task_id", "").strip()
            and current_hash
            and metadata.get("video_sha256") == current_hash
        )
        if not valid:
            missing.append(int(scene.scene_number))
        elif _draft_expired(metadata.get("provider_created_at"), metadata.get("provider_expires_at")):
            expired.append(int(scene.scene_number))
    return {
        "draft_ready": bool(project.scenes) and not missing and not expired,
        "draft_missing_scenes": missing,
        "draft_expired_scenes": expired,
    }


@router.get("/{project_id}", response_model=ProjectResponse)
def get_project(project_id: int, db_session: Session = Depends(get_db_session)):
    """
    获取项目详情

    Args:
        project_id: 项目 ID

    Returns:
        项目详细信息

    Raises:
        HTTPException: 项目不存在时抛出 404
    """
    try:
        logger.info(f"获取项目详情: project_id={project_id}")

        project_manager = ProjectManager(db_session)
        db_project = project_manager.get_project(project_id)

        if db_project is None:
            logger.warning(f"项目不存在: project_id={project_id}")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"项目不存在: {project_id}"
            )

        return ProjectResponse.model_validate(db_project).model_copy(
            update=_draft_evidence_status(db_project)
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取项目详情失败: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="获取项目详情时发生错误"
        )


@router.put("/{project_id}", response_model=ProjectResponse)
def update_project(project_id: int, project: ProjectUpdate, db_session: Session = Depends(get_db_session)):
    """
    更新项目信息

    Args:
        project_id: 项目 ID
        project: 项目更新请求

    Returns:
        更新后的项目信息

    Raises:
        HTTPException: 项目不存在或更新失败时抛出
    """
    try:
        logger.info(f"更新项目: project_id={project_id}")

        project_manager = ProjectManager(db_session)

        # 构建更新数据（只包含非 None 的字段）
        update_data = {}
        if project.name is not None:
            update_data["name"] = project.name
        if project.description is not None:
            update_data["description"] = project.description
        if project.theme is not None:
            update_data["theme"] = project.theme
        if project.outline is not None:
            update_data["outline"] = project.outline
        if project.status is not None:
            raise ValueError("生产状态由任务系统管理")

        db_project = project_manager.update_project(project_id, **update_data)

        if db_project is None:
            logger.warning(f"项目不存在: project_id={project_id}")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"项目不存在: {project_id}"
            )

        logger.info(f"项目更新成功: project_id={project_id}")
        return db_project

    except HTTPException:
        raise
    except ValueError as e:
        logger.warning(f"项目更新失败（输入验证）: {e}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )
    except Exception as e:
        logger.error(f"项目更新失败: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="更新项目时发生错误"
        )


@router.delete("/{project_id}", response_model=MessageResponse)
def delete_project(project_id: int, db_session: Session = Depends(get_db_session)):
    """
    删除项目

    Args:
        project_id: 项目 ID

    Returns:
        删除成功消息

    Raises:
        HTTPException: 项目不存在或删除失败时抛出
    """
    try:
        logger.info(f"删除项目: project_id={project_id}")

        project_manager = ProjectManager(db_session)
        success = project_manager.delete_project(project_id)

        if not success:
            logger.warning(f"项目不存在: project_id={project_id}")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"项目不存在: {project_id}"
            )

        logger.info(f"项目删除成功: project_id={project_id}")
        return MessageResponse(
            message="项目删除成功",
            detail=f"项目 {project_id} 及其关联文件已删除"
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"项目删除失败: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="删除项目时发生错误"
        )


@router.get("", response_model=ProjectListResponse)
def list_projects(
    status_filter: Optional[str] = Query(None, description="按状态过滤"),
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(10, ge=1, le=100, description="每页数量"),
    current_user=Depends(get_current_user),
    db_session: Session = Depends(get_db_session)
):
    """
    列出项目

    Args:
        status_filter: 状态过滤（可选）
        page: 页码（从 1 开始）
        page_size: 每页数量

    Returns:
        项目列表和分页信息
    """
    try:
        logger.info(f"列出项目: status={status_filter}, page={page}, page_size={page_size}")

        project_manager = ProjectManager(db_session)

        total = project_manager.count_projects(status=status_filter, user_id=current_user.id)
        projects = project_manager.list_projects(
            status=status_filter,
            limit=page_size,
            offset=(page - 1) * page_size,
            user_id=current_user.id,
        )

        return ProjectListResponse(
            total=total,
            page=page,
            page_size=page_size,
            projects=projects
        )

    except Exception as e:
        logger.error(f"列出项目失败: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="列出项目时发生错误"
        )


@router.post("/{project_id}/generate-script", response_model=ProjectResponse)
def generate_script(project_id: int, request: GenerateScriptRequest, db_session: Session = Depends(get_db_session)):
    """
    生成剧本

    Args:
        project_id: 项目 ID
        request: 剧本生成请求

    Returns:
        更新后的项目信息（包含角色和分镜）

    Raises:
        HTTPException: 项目不存在或生成失败时抛出
    """
    try:
        logger.info(f"生成剧本: project_id={project_id}")

        project_manager = ProjectManager(db_session)
        script_generator = ScriptGenerator(db_session)

        # 检查项目是否存在
        db_project = project_manager.get_project(project_id)
        if db_project is None:
            logger.warning(f"项目不存在: project_id={project_id}")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"项目不存在: {project_id}"
            )

        # 使用请求中的主题和大纲，如果没有提供或为空字符串则使用项目中的
        theme = request.theme.strip() if request.theme and request.theme.strip() else db_project.theme
        outline = request.outline.strip() if request.outline and request.outline.strip() else db_project.outline

        # 如果仍然没有theme和outline，抛出错误
        if not theme and not outline:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="主题(theme)和大纲(outline)至少需要提供一个。请在项目设置中添加主题或大纲。"
            )

        # 生成剧本（使用增强版参数）
        logger.info(f"开始生成剧本: project_id={project_id}")
        script_generator.generate_script(
            project_id=project_id,
            theme=theme,
            outline=outline,
            num_scenes=request.num_scenes,
            num_characters=request.num_characters,
            style=request.style,
            num_chapters=request.num_chapters,
            temperature=request.temperature,
            max_tokens=request.max_tokens
        )

        # 更新项目状态
        project_manager.update_project(project_id, status="script_generated")

        # 返回更新后的项目信息
        db_project = project_manager.get_project(project_id)
        logger.info(f"剧本生成成功: project_id={project_id}, characters={len(db_project.characters)}, scenes={len(db_project.scenes)}")

        return db_project

    except HTTPException:
        raise
    except ValueError as e:
        logger.warning(f"剧本生成失败（输入验证）: {e}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )
    except Exception as e:
        error_msg = str(e)
        # 使用%s而不是f-string避免JSON中的花括号导致KeyError
        logger.error("剧本生成失败: %s", error_msg, exc_info=True)

        # 检查是否是LLM服务相关错误
        if "llama-cpp-python" in error_msg or "LLM 服务初始化失败" in error_msg:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="剧本生成功能需要LLM服务,但当前未配置。请手动创建剧本或联系管理员配置LLM服务。"
            )

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"剧本生成失败: {error_msg}"
        )


@router.post("/{project_id}/repair-script", response_model=ProjectResponse)
def repair_script(project_id: int, db_session: Session = Depends(get_db_session)):
    """Rewrite the current script from story-room evidence before visual generation."""
    project = db_session.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=f"项目不存在: {project_id}")
    if project.status == ProjectStatus.IN_PRODUCTION:
        raise HTTPException(status_code=409, detail="项目正在制作，请等待当前任务结束")
    scenes = db_session.query(Scene).filter(Scene.project_id == project_id).order_by(Scene.scene_number).all()
    if not scenes:
        raise HTTPException(status_code=400, detail="没有可供重写的分镜")

    try:
        from src.utils.storage import storage_manager
        parsed_script = json.loads(project.script) if project.script else {}
        if not isinstance(parsed_script, dict):
            parsed_script = {}
        if not parsed_script.get("characters"):
            parsed_script["characters"] = [
                {"name": character.name, "description": character.description}
                for character in project.characters
            ]
        if not parsed_script.get("scenes"):
            parsed_script["scenes"] = [
                {
                    "scene_number": scene.scene_number,
                    "description": scene.visual_description,
                    "dialogue": scene.dialogue,
                    "speaker": scene.character_name,
                }
                for scene in scenes
            ]
        if not parsed_script.get("scenes"):
            raise ScriptParseError("当前项目没有结构化剧本分镜")

        review_path = storage_manager.get_project_path(project_id) / "reviews" / "production_story.json"
        if review_path.is_file():
            failed_review = json.loads(review_path.read_text(encoding="utf-8"))
        else:
            story_report = StoryRoomQualityService().evaluate(
                project,
                scenes,
                {scene["scene_number"]: scene for scene in parsed_script["scenes"]},
            ).to_dict()
            failed_review = {
                "status": "needs_review",
                "review": {
                    "issues": [{
                        "reason": "story-room gate missing: " + ", ".join(story_report["missing"]),
                        "scene_number": 1,
                    }],
                },
            }
        generator = ScriptGenerator(db_session)
        repaired_script, reviewed = generator.repair_script_for_review(
            project=project,
            parsed_script=parsed_script,
            failed_review=failed_review,
            review_path=review_path,
            max_attempts=3,
        )
        require_passed(reviewed)
        generator._save_script_to_db(project, repaired_script)
        project.script = json.dumps(repaired_script, ensure_ascii=False)
        project.status = ProjectStatus.SCRIPT_GENERATED
        db_session.commit()
        return project
    except HTTPException:
        raise
    except (ScriptParseError, ValueError) as exc:
        db_session.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        db_session.rollback()
        logger.error(f"重写剧本失败: {exc}", exc_info=True)
        raise HTTPException(status_code=500, detail="重写剧本失败，请检查 LLM 和故事审核服务配置") from exc


@router.get("/{project_id}/storyboard-pack")
def storyboard_pack(project_id: int, db_session: Session = Depends(get_db_session)):
    """Download planning instructions only; never read asset paths from a script."""
    import io
    import json
    import zipfile
    from fastapi.responses import Response
    from src.services.storyboard_skill import audit_storyboard

    project = db_session.get(Project, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")
    try:
        script = json.loads(project.script or "{}")
        items = script["scenes"]
        if not isinstance(items, list) or not items or any(
            not isinstance(item, dict) or item.get("scene_number") != index
            for index, item in enumerate(items, 1)
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise HTTPException(409, "请先生成编号连续的分镜")
    board = audit_storyboard(items, roster=script.get("characters"), source=script.get("source_outline"))
    if board["status"] == "unavailable":
        raise HTTPException(503, board["error"])
    production = board["production"]
    delivery = production["review"]["delivery"]
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(delivery, ensure_ascii=False, indent=2))
        archive.writestr("audit.json", json.dumps(board, ensure_ascii=False))
        for i, binding in enumerate(production["bindings"], 1):
            archive.writestr(f"E01-{i:02d}/seedance.md", binding["direction"])
    return Response(stream.getvalue(), media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="storyboard-{project_id}.zip"',
    })


@router.post("/{project_id}/compile-shot-contracts")
def compile_shot_contracts(project_id: int, db_session: Session = Depends(get_db_session)):
    """Upgrade missing shot execution contracts without calling the LLM."""
    project = db_session.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=f"项目不存在: {project_id}")
    if project.status == ProjectStatus.IN_PRODUCTION:
        raise HTTPException(status_code=409, detail="项目正在制作，请等待当前任务结束")
    try:
        result = ScriptGenerator(
            db_session, initialize_llm=False,
        ).compile_existing_shot_contracts(project)
        db_session.commit()
        return result
    except ScriptParseError as exc:
        db_session.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{project_id}/regenerate-scene", response_model=ProjectResponse)
def regenerate_scene(project_id: int, request: RegenerateSceneRequest, db_session: Session = Depends(get_db_session)):
    """
    重新生成指定分镜

    Args:
        project_id: 项目 ID
        request: 重新生成分镜请求

    Returns:
        更新后的项目信息

    Raises:
        HTTPException: 项目不存在或分镜不存在时抛出
    """
    try:
        logger.info(f"重新生成分镜: project_id={project_id}, scene_number={request.scene_number}")

        project_manager = ProjectManager(db_session)
        script_generator = ScriptGenerator(db_session)

        # 检查项目是否存在
        db_project = project_manager.get_project(project_id)
        if db_project is None:
            logger.warning(f"项目不存在: project_id={project_id}")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"项目不存在: {project_id}"
            )

        # 重新生成分镜
        script_generator.regenerate_scene(project_id, request.scene_number, request.new_description)

        # 返回更新后的项目信息
        db_project = project_manager.get_project(project_id)
        logger.info(f"分镜重新生成成功: project_id={project_id}, scene_number={request.scene_number}")

        return db_project

    except HTTPException:
        raise
    except ValueError as e:
        logger.warning(f"分镜重新生成失败（输入验证）: {e}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )
    except Exception as e:
        logger.error(f"分镜重新生成失败: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"分镜重新生成失败: {e}"
        )


@router.post("/{project_id}/motion-references")
def upload_motion_reference(project_id: int, file: UploadFile = File(...),
                            db_session: Session = Depends(get_db_session)):
    """Store a project-owned source clip independently of the scene edit."""
    project = db_session.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(404, "项目不存在")
    if project.status == ProjectStatus.IN_PRODUCTION:
        raise HTTPException(409, "项目正在制作，不能修改动作参考视频")
    try:
        return union_reference.store_upload(project_id, file.filename, file.file)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/{project_id}/bgm")
def upload_project_bgm(
    project_id: int,
    file: UploadFile = File(...),
    current_user=Depends(get_current_user),
    db_session: Session = Depends(get_db_session),
):
    """Store a project-owned BGM asset for ducked final composition."""
    project = db_session.query(Project).filter(
        Project.id == project_id,
        Project.user_id == current_user.id,
    ).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    if project.status == ProjectStatus.IN_PRODUCTION:
        raise HTTPException(status_code=409, detail="项目正在制作，不能修改背景音乐")
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in {".mp3", ".wav", ".m4a", ".aac", ".ogg"}:
        raise HTTPException(status_code=400, detail="BGM 仅支持 MP3、WAV、M4A、AAC 或 OGG")
    music_dir = storage_manager.get_project_path(project_id) / "music"
    music_dir.mkdir(parents=True, exist_ok=True)
    destination = music_dir / f"bgm{suffix}"
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=music_dir,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            shutil.copyfileobj(file.file, stream)
        size = temporary_path.stat().st_size
        if size <= 0:
            raise HTTPException(status_code=400, detail="BGM 文件为空")
        os.replace(temporary_path, destination)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise
    return {
        "project_id": project_id,
        "bgm_path": str(destination),
        "filename": Path(file.filename or destination.name).name,
        "size": size,
    }


@router.post("/{project_id}/produce", response_model=ProductionTaskResponse)
def produce_video(
    project_id: int,
    request: ProductionOptions | None = None,
    db_session: Session = Depends(get_db_session)
):
    """
    提交视频生产任务

    Args:
        project_id: 项目 ID

    Returns:
        生产任务信息

    Raises:
        HTTPException: 项目不存在或提交失败时抛出
    """
    try:
        logger.info(f"提交生产任务: project_id={project_id}")

        project_manager = ProjectManager(db_session)
        task_orchestrator = TaskOrchestrator(db_session)

        # 检查项目是否存在
        db_project = project_manager.get_project(project_id)
        if db_project is None:
            logger.warning(f"项目不存在: project_id={project_id}")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"项目不存在: {project_id}"
            )

        # 检查项目是否有分镜
        if not db_project.scenes:
            logger.warning(f"项目没有分镜: project_id={project_id}")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="项目没有分镜，请先生成剧本"
            )

        # 创建生产任务
        options = request or ProductionOptions()
        if options.add_bgm:
            if not options.bgm_path:
                raise HTTPException(status_code=422, detail="启用背景音乐时必须先上传 BGM")
            bgm_candidate = Path(options.bgm_path).resolve()
            project_root = storage_manager.get_project_path(project_id).resolve()
            if (
                bgm_candidate.suffix.lower() not in {".mp3", ".wav", ".m4a", ".aac", ".ogg"}
                or not bgm_candidate.is_file()
                or not bgm_candidate.is_relative_to(project_root)
            ):
                raise HTTPException(status_code=422, detail="BGM 必须是当前项目已上传的音频文件")
        normalized_options = _normalized_production_options(options)
        provider = options.provider.strip() or None if isinstance(options.provider, str) else options.provider
        request_mode = options.request_mode.strip() or None if isinstance(options.request_mode, str) else options.request_mode
        celery_task_id = task_orchestrator.create_production_task(
            project_id,
            provider=provider,
            request_mode=request_mode,
            multi_shot=options.multi_shot,
            native_audio=options.native_audio,
            draft=options.draft,
            draft_task_id=options.draft_task_id,
            model=options.model,
            add_bgm=options.add_bgm,
            bgm_path=options.bgm_path,
            bgm_volume=options.bgm_volume,
            **normalized_options,
        )

        # 更新项目状态

        # 查询任务记录
        from src.database.models import Task as TaskModel
        task_record = db_session.query(TaskModel).filter(
            TaskModel.celery_task_id == celery_task_id
        ).first()

        if not task_record:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="任务记录创建失败"
            )

        logger.info(f"生产任务创建成功: task_id={task_record.id}, project_id={project_id}")

        return ProductionTaskResponse(
            task_id=task_record.celery_task_id,
            project_id=task_record.project_id,
            status=task_record.status.value,
            progress=task_record.progress,
            current_step=str(task_record.current_step),
            total_steps=task_record.total_steps,
            created_at=task_record.created_at,
            updated_at=task_record.updated_at,
            error_message=task_record.error_message
        )

    except HTTPException:
        raise
    except ValueError as e:
        detail = str(e)
        logger.warning(f"提交生产任务被阻断: {detail}")
        raise HTTPException(
            status_code=_production_error_status(detail),
            detail=detail,
        )
    except Exception as e:
        logger.error(f"提交生产任务失败: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="提交生产任务时发生错误"
        )


@router.post("/{project_id}/promote-drafts", response_model=ProductionTaskResponse)
def promote_seedance_drafts(
    project_id: int,
    db_session: Session = Depends(get_db_session),
):
    """Promote every saved Seedance Draft task to a final video task."""
    project = db_session.query(Project).filter(Project.id == project_id).first()
    if not project or not project.scenes:
        raise HTTPException(status_code=404, detail="项目不存在或没有分镜")
    if project.status == ProjectStatus.IN_PRODUCTION:
        raise HTTPException(status_code=409, detail="项目正在制作，请等待当前 Draft 提升任务结束")
    if project.status == ProjectStatus.COMPLETED and str(project.final_video_path or "").strip():
        raise HTTPException(status_code=409, detail="项目已完成，不能重复提升 Draft")
    draft_ids: dict[int, str] = {}
    draft_models: set[str] = set()
    draft_output_formats: set[str] = set()
    draft_watermarks: set[bool] = set()
    draft_return_last_frames: set[bool] = set()
    expired = []
    missing = []
    for scene in sorted(project.scenes, key=lambda item: item.scene_number):
        scene_video_path = Path(scene.video_path) if scene.video_path else None
        provider_path = Path(scene.video_path).with_suffix(".provider.json") if scene.video_path else None
        data = None
        if provider_path and provider_path.is_file():
            try:
                data = json.loads(provider_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = None
        task_id = data.get("provider_task_id") if isinstance(data, dict) else None
        is_draft = bool(data.get("requested_draft")) if isinstance(data, dict) else False
        if isinstance(task_id, str) and task_id.strip() and is_draft:
            if data.get("provider_name") != "seedance_api":
                missing.append(scene.scene_number)
                continue
            current_video_hash = (
                file_hash(scene_video_path)
                if scene_video_path and scene_video_path.is_file()
                else None
            )
            if not current_video_hash or data.get("video_sha256") != current_video_hash:
                missing.append(scene.scene_number)
                continue
            if isinstance(data, dict) and _draft_expired(
                data.get("provider_created_at"), data.get("provider_expires_at")
            ):
                expired.append(scene.scene_number)
            draft_ids[scene.id] = task_id.strip()
            requested_model = data.get("requested_model") if isinstance(data, dict) else None
            if isinstance(requested_model, str) and requested_model.strip():
                draft_models.add(requested_model.strip())
            requested_output_format = data.get("requested_output_format") if isinstance(data, dict) else None
            if isinstance(requested_output_format, str) and requested_output_format.strip():
                draft_output_formats.add(requested_output_format.strip().lower())
            requested_watermark = data.get("requested_watermark") if isinstance(data, dict) else None
            if isinstance(requested_watermark, bool):
                draft_watermarks.add(requested_watermark)
            requested_return_last_frame = data.get("requested_return_last_frame") if isinstance(data, dict) else None
            if isinstance(requested_return_last_frame, bool):
                draft_return_last_frames.add(requested_return_last_frame)
        else:
            missing.append(scene.scene_number)
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"以下分镜没有可提升的 Draft 任务 ID: {', '.join(map(str, missing))}",
        )
    if expired:
        raise HTTPException(
            status_code=410,
            detail=f"以下分镜的 Seedance Draft 已超过 7 天有效期，无法提升: {', '.join(map(str, expired))}",
        )
    if len(draft_models) > 1:
        raise HTTPException(
            status_code=400,
            detail="Draft 分镜使用了多个 Seedance 模型，不能在同一个提升任务中混合提升",
        )
    if len(draft_output_formats) > 1:
        raise HTTPException(
            status_code=400,
            detail="Draft 分镜使用了多个输出格式，不能在同一个提升任务中混合提升",
        )
    if len(draft_watermarks) > 1:
        raise HTTPException(
            status_code=400,
            detail="Draft 分镜使用了不同的水印设置，不能在同一个提升任务中混合提升",
        )
    if len(draft_return_last_frames) > 1:
        raise HTTPException(
            status_code=400,
            detail="Draft 分镜使用了不同的尾帧设置，不能在同一个提升任务中混合提升",
        )
    draft_model = next(iter(draft_models), None)
    draft_output_format = next(iter(draft_output_formats), None)
    draft_watermark = next(iter(draft_watermarks), None)
    draft_return_last_frame = next(iter(draft_return_last_frames), None)
    try:
        orchestrator = TaskOrchestrator(db_session)
        celery_task_id = orchestrator.create_production_task(
            project_id,
            generate_images=False,
            generate_videos=True,
            generate_audios=False,
            generate_subtitles=False,
            provider="seedance_api",
            request_mode="reference",
            draft=False,
            draft_task_ids=draft_ids,
            model=draft_model,
            output_format=draft_output_format,
            watermark=draft_watermark,
            return_last_frame=draft_return_last_frame,
        )
        from src.database.models import Task as TaskModel
        task_record = db_session.query(TaskModel).filter(TaskModel.celery_task_id == celery_task_id).first()
        if not task_record:
            raise HTTPException(status_code=500, detail="Draft 提升任务记录创建失败")
        return ProductionTaskResponse(
            task_id=task_record.celery_task_id,
            project_id=task_record.project_id,
            status=task_record.status.value,
            progress=task_record.progress,
            current_step=str(task_record.current_step),
            total_steps=task_record.total_steps,
            created_at=task_record.created_at,
            updated_at=task_record.updated_at,
            error_message=task_record.error_message,
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=_production_error_status(str(exc)), detail=str(exc))


@router.post("/{project_id}/regenerate-images", response_model=ProductionTaskResponse)
def regenerate_images(
    project_id: int,
    db_session: Session = Depends(get_db_session)
):
    """
    重新生成图像（不重新生成剧本）

    当图像生成出错时，可以只重新生成图像而不需要重新生成剧本。
    此操作会清除所有已生成的图像，然后根据现有的剧本和分镜重新生成。

    Args:
        project_id: 项目 ID

    Returns:
        生产任务信息

    Raises:
        HTTPException: 项目不存在或提交失败时抛出
    """
    try:
        logger.info(f"重新生成图像: project_id={project_id}")

        project_manager = ProjectManager(db_session)
        task_orchestrator = TaskOrchestrator(db_session)

        # 检查项目是否存在
        db_project = project_manager.get_project(project_id)
        if db_project is None:
            logger.warning(f"项目不存在: project_id={project_id}")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"项目不存在: {project_id}"
            )

        # 检查项目是否有分镜
        if not db_project.scenes:
            logger.warning(f"项目没有分镜: project_id={project_id}")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="项目没有分镜，请先生成剧本"
            )

        # 创建生产任务（只生成图像和视频）
        celery_task_id = task_orchestrator.create_production_task(project_id)

        # 更新项目状态

        # 查询任务记录
        from src.database.models import Task as TaskModel
        task_record = db_session.query(TaskModel).filter(
            TaskModel.celery_task_id == celery_task_id
        ).first()

        if not task_record:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="任务记录创建失败"
            )

        logger.info(f"重新生成图像任务创建成功: task_id={task_record.id}, project_id={project_id}")

        return ProductionTaskResponse(
            task_id=task_record.celery_task_id,
            project_id=task_record.project_id,
            status=task_record.status.value,
            progress=task_record.progress,
            current_step=str(task_record.current_step),
            total_steps=task_record.total_steps,
            created_at=task_record.created_at,
            updated_at=task_record.updated_at,
            error_message=task_record.error_message
        )

    except HTTPException:
        raise
    except ValueError as e:
        detail = str(e)
        logger.warning(f"重新生成图像被阻断: {detail}")
        raise HTTPException(
            status_code=_production_error_status(detail),
            detail=detail,
        )
    except Exception as e:
        logger.error(f"重新生成图像失败: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="重新生成图像时发生错误"
        )


@router.post("/{project_id}/repair-scene", response_model=ProductionTaskResponse)
def repair_scene_generation(
    project_id: int,
    request: RepairSceneRequest,
    db_session: Session = Depends(get_db_session),
):
    if request.video_render_mode is not None or request.provider is not None:
        raise HTTPException(
            status_code=422,
            detail="Per-repair video_render_mode and provider overrides are not supported",
        )
    try:
        task_orchestrator = TaskOrchestrator(db_session)
        celery_task_id = task_orchestrator.create_scene_repair_task(
            project_id,
            request.scene_number,
            request.action,
        )
        from src.database.models import Task as TaskModel
        task_record = db_session.query(TaskModel).filter(
            TaskModel.celery_task_id == celery_task_id
        ).first()
        if not task_record:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="返工任务记录创建失败",
            )
        return ProductionTaskResponse(
            task_id=task_record.celery_task_id,
            project_id=task_record.project_id,
            status=task_record.status.value,
            progress=task_record.progress,
            current_step=str(task_record.current_step),
            total_steps=task_record.total_steps,
            created_at=task_record.created_at,
            updated_at=task_record.updated_at,
            error_message=task_record.error_message,
        )
    except HTTPException:
        raise
    except ValueError as e:
        detail = str(e)
        logger.warning(f"返工任务被阻断: {detail}")
        raise HTTPException(status_code=_production_error_status(detail), detail=detail)
    except Exception as e:
        logger.error(f"创建返工任务失败: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="创建返工任务时发生错误",
        )


@router.post("/{project_id}/repair-queue/auto", response_model=RepairQueueAutoRunResponse)
def run_auto_repair_queue(
    project_id: int,
    request: RepairQueueAutoRunRequest,
    current_user=Depends(get_current_user),
    db_session: Session = Depends(get_db_session),
):
    if request.action and repair_execution_mode(request.action) != "auto":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"指定返修动作不可自动执行: {request.action}",
        )
    review = _build_generation_review(project_id, current_user, db_session)
    budget = RepairBudget(project_id)
    if not request.dry_run and review.get("summary", {}).get("status") in {"ready", "ready_for_seed_dance_candidate"}:
        budget.reset()
    loop_plan = build_quality_loop_plan(
        review.get("summary", {}), request.max_actions, request.action,
    )
    selected, exhausted = budget.filter(loop_plan["selected"], reserve=not request.dry_run)
    skipped = loop_plan["skipped"] + exhausted
    if request.dry_run:
        return RepairQueueAutoRunResponse(
            project_id=project_id,
            status="planned" if selected else ("manual_review_required" if exhausted else "no_auto_actions"),
            dry_run=True,
            submitted=[],
            skipped=skipped,
            considered=selected,
        )

    submitted = []
    task_orchestrator = TaskOrchestrator(db_session)
    from src.database.models import Task as TaskModel

    if selected:
        try:
            if len(selected) == 1 and selected[0].get("scene_number") is None:
                celery_task_id = task_orchestrator.create_final_composition_repair_task(project_id)
            elif len(selected) == 1:
                celery_task_id = task_orchestrator.create_scene_repair_task(
                    project_id, selected[0]["scene_number"], selected[0]["action"],
                )
            else:
                celery_task_id = task_orchestrator.create_repair_batch_task(project_id, selected)
            task_record = db_session.query(TaskModel).filter(
                TaskModel.celery_task_id == celery_task_id
            ).first()
            submitted.extend({
                **item, "task_id": celery_task_id,
                "status": task_record.status.value if task_record else "submitted",
            } for item in selected)
        except ValueError as exc:
            budget.release(selected)
            skipped.extend({**item, "reason": str(exc)} for item in selected)
        except Exception as exc:
            logger.error(f"自动返工任务创建失败: {exc}", exc_info=True)
            budget.release(selected)
            skipped.extend({**item, "reason": "task_submission_failed"} for item in selected)
        else:
            budget.record(selected)

    benign_skips = {
        "duplicate_action",
        "stage_already_selected",
        "scene_already_selected",
        # A video repair is intentionally deferred when the same scene's
        # keyframe repair is submitted in this cycle; it is not a submission
        # failure and must not downgrade the cycle to ``partial``.
        "keyframe_repair_required",
        "project_repair_deferred",
        "project_repair_selected",
    }
    actionable_skips = [
        item for item in skipped
        if item.get("reason") not in benign_skips
    ]
    if submitted and actionable_skips:
        result_status = "partial"
    elif submitted:
        result_status = "submitted"
    elif selected:
        result_status = "blocked"
    elif exhausted:
        result_status = "manual_review_required"
    else:
        result_status = "no_auto_actions"
    cycle = RepairCycleStore(project_id).record(
        status=result_status,
        submitted=submitted,
        skipped=skipped,
        considered=selected,
    )
    return RepairQueueAutoRunResponse(
        project_id=project_id,
        status=result_status,
        dry_run=False,
        submitted=submitted,
        skipped=skipped,
        considered=selected,
        cycle_id=cycle["cycle_id"],
    )


@router.get("/{project_id}/quality-loop/plan")
def get_quality_loop_plan(
    project_id: int,
    max_actions: int = Query(5, ge=1, le=20, description="本轮最多规划的自动返工任务数"),
    action: str | None = Query(None, min_length=1, max_length=100, description="只预览指定的自动返工动作"),
    current_user=Depends(get_current_user),
    db_session: Session = Depends(get_db_session),
):
    if action and repair_execution_mode(action) != "auto":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"指定返修动作不可自动执行: {action}",
        )
    review = _build_generation_review(project_id, current_user, db_session)
    summary = review.get("summary", {})
    return {
        "project_id": project_id,
        "summary_status": summary.get("status"),
        "quality_scorecard": summary.get("quality_scorecard", {}),
        "recent_cycles": RepairCycleStore(project_id).recent(5),
        "plan": build_quality_loop_plan(summary, max_actions, action),
    }


@router.get("/{project_id}/production-task")
def latest_production_task(project_id: int, db_session: Session = Depends(get_db_session)):
    from src.database.models import Task
    task = db_session.query(Task).filter(Task.project_id == project_id).order_by(Task.id.desc()).first()
    if task is None:
        return None
    import json
    from src.utils.storage import storage_manager
    result = TaskOrchestrator(db_session).get_task_status(task.celery_task_id)
    path = storage_manager.get_project_path(project_id) / "production_progress.json"
    if path.is_file():
        try:
            progress = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError) as exc:
            logger.warning(f"忽略损坏的生产进度 sidecar: project_id={project_id}, error={exc}")
        else:
            if isinstance(progress, dict) and progress.get("celery_task_id") == task.celery_task_id:
                result["live_step"] = progress
    return result


from src.api.schemas import SceneUpdate


@router.post("/{project_id}/scenes/{scene_number}/decompose")
def decompose_scene(
    project_id: int,
    scene_number: int,
    request: ShotDecompositionRequest,
    db_session: Session = Depends(get_db_session),
):
    project = db_session.query(Project).filter(Project.id == project_id).first()
    scene = db_session.query(Scene).filter(
        Scene.project_id == project_id,
        Scene.scene_number == scene_number,
    ).first()
    if project is None or scene is None:
        raise HTTPException(status_code=404, detail="项目或分镜不存在")
    service = ShotDecompositionService(db_session)
    try:
        plan = service.plan(project, scene) if request.dry_run else service.apply(project, scene)
    except ShotDecompositionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        **plan,
        "applied": not request.dry_run,
    }


@router.put("/{project_id}/scenes/{scene_number}", response_model=ProjectResponse)
def update_scene(project_id: int, scene_number: int, request: SceneUpdate, db_session: Session = Depends(get_db_session)):
    import json
    from src.database.models import Scene, Project
    from src.models.shot_specification import ShotSpecification
    project = db_session.query(Project).filter(Project.id == project_id).first()
    scene = db_session.query(Scene).filter(Scene.project_id == project_id, Scene.scene_number == scene_number).first()
    if not scene or not request.visual_description.strip():
        raise HTTPException(400, "分镜不存在或描述为空")
    if project is None:
        raise HTTPException(404, "项目不存在")
    if project.status == ProjectStatus.IN_PRODUCTION:
        raise HTTPException(409, "项目正在制作，不能修改分镜")

    project_characters = db_session.query(Character).filter(Character.project_id == project_id).all()
    character_names = {character.name for character in project_characters}
    speaker = request.character_name.strip() if request.character_name else None
    if speaker and speaker not in character_names:
        raise HTTPException(422, f"角色不存在于当前项目: {speaker}")

    script = {}
    if project.script:
        try:
            script = json.loads(project.script)
        except (TypeError, ValueError):
            raise HTTPException(409, "项目脚本数据损坏，无法安全编辑分镜")
    script_items = script.get("scenes", []) if isinstance(script, dict) else []
    if not isinstance(script, dict) or not isinstance(script_items, list):
        raise HTTPException(409, "项目脚本数据损坏，无法安全编辑分镜")
    from src.services.scene_context import parse_scene_number
    matches = [
        item for item in script_items if isinstance(item, dict)
        and parse_scene_number(item.get("scene_number")) == scene_number
    ]
    if len(matches) > 1 or any(
        isinstance(item, dict) and item.get("scene_number") == scene_number
        and type(item["scene_number"]) is not int for item in script_items
    ):
        raise HTTPException(409, "分镜编号重复或无效，无法安全编辑分镜")
    script_item = matches[0] if matches else None
    old_script = project.script
    old_spec = (script_item or {}).get("shot_spec") or {}
    try:
        stored = ShotSpecification.model_validate(old_spec)
    except ValueError as exc:
        raise HTTPException(409, "原镜头规格无效，无法安全更新运动轨迹") from exc
    updating_spec = "shot_spec" in request.model_fields_set
    new_spec = (request.shot_spec or ShotSpecification()) if updating_spec else stored
    if updating_spec and (stored.union_control or new_spec.union_control):
        if (request.previous_union_control != stored.union_control
                or (request.previous_motion_reference_video or "") != stored.motion_reference_video):
            raise HTTPException(409, "参考视频或控制模式已更新，请刷新分镜后再编辑")
        if new_spec.union_control:
            try:
                union_reference.require_project_source(project_id, new_spec.motion_reference_video)
            except (ValueError, OSError, RuntimeError) as exc:
                raise HTTPException(422, "请重新上传当前项目的动作参考视频") from exc
    if request.previous_motion_tracks is not None and request.previous_motion_tracks != stored.motion_tracks:
        raise HTTPException(409, "运动轨迹已在其他窗口更新，请刷新后重新编辑")
    if stored.motion_tracks and updating_spec and (
        (request.shot_spec is not None and "motion_tracks" not in request.shot_spec.model_fields_set)
        or (request.previous_motion_tracks is None and new_spec.motion_tracks != stored.motion_tracks)
    ):
        raise HTTPException(409, "请先刷新分镜，再明确修改或清空现有运动轨迹")
    existing_visible = script_item.get("characters") if isinstance(script_item, dict) else None
    if isinstance(existing_visible, str):
        existing_visible = [existing_visible]
    if not isinstance(existing_visible, list):
        existing_visible = []
    existing_visible = list(dict.fromkeys(
        name.strip() for name in existing_visible
        if isinstance(name, str) and name.strip()
    ))
    if request.characters is not None:
        visible_characters = list(dict.fromkeys(name.strip() for name in request.characters if name.strip()))
        unknown = [name for name in visible_characters if name not in character_names]
        if unknown:
            raise HTTPException(422, f"可见角色不存在于当前项目: {', '.join(unknown)}")
    else:
        # Preserve an existing two-shot only when the edited visual description
        # still names the second actor; never carry a stale actor into a new shot.
        visual_text = request.visual_description.strip().lower()
        visible_characters = [
            name for name in existing_visible
            if name == speaker or name.lower() in visual_text
        ]
        if speaker and speaker not in visible_characters and (
            not script_item or "characters" not in script_item or speaker.lower() in visual_text
        ):
            visible_characters.insert(0, speaker)

    if request.shot_spec is not None:
        state_names = [state.character_name for state in request.shot_spec.character_states]
        if len(set(state_names)) != len(state_names):
            raise HTTPException(422, "镜头角色状态不能重复")
        if any(name not in visible_characters for name in state_names):
            raise HTTPException(422, "镜头角色状态必须属于当前可见角色")
    elif "shot_spec" not in request.model_fields_set and isinstance(script_item, dict):
        stored_spec = script_item.get("shot_spec")
        if isinstance(stored_spec, dict):
            states = stored_spec.get("character_states") or []
            if any(state.get("character_name") not in visible_characters for state in states):
                raise HTTPException(422, "可见角色已改变，请同时更新或清空镜头规格")

    original_description = scene.visual_description.strip()
    same_scene = (
        scene.visual_description.strip() == request.visual_description.strip()
        and (scene.character_name or None) == speaker
        and existing_visible == visible_characters
    )
    same_dialogue = (scene.dialogue or "").strip() == (request.dialogue or "").strip()
    if new_spec.union_control and len(visible_characters) > 1:
        raise HTTPException(422, "Union Control 仅支持单人或空镜")
    keep_opening = bool(
        stored.motion_tracks or new_spec.motion_tracks or stored.union_control or new_spec.union_control
    ) and same_scene and (
        stored.keyframe_contract() == new_spec.keyframe_contract()
    )
    opening_hash = None
    if new_spec.motion_tracks:
        if not keep_opening:
            raise HTTPException(409, "首帧内容已修改，请先移除运动轨迹，生成新首帧后再绘制")
        if not scene.image_path or not Path(scene.image_path).is_file():
            raise HTTPException(409, "请先生成首帧，再绘制运动轨迹")
        opening_hash = file_hash(Path(scene.image_path))
        expected = (script_item or {}).get("motion_track_opening_sha256")
        if expected and expected != opening_hash and stored.motion_tracks == new_spec.motion_tracks:
            raise HTTPException(409, "运动轨迹的首帧已改变，请先核对新图并重新绘制轨迹")
    scene.visual_description = request.visual_description.strip()
    scene.dialogue = request.dialogue.strip() if request.dialogue else None
    scene.character_name = speaker
    # A track is drawn on the approved opening frame and only affects the video.
    scene.video_path = None
    if not keep_opening:
        scene.image_prompt = None
        scene.image_path = None
    if not keep_opening or not same_dialogue:
        scene.audio_path = scene.subtitle_path = None
        scene.audio_duration = None
    project.final_video_path = None
    project.status = ProjectStatus.SCRIPT_GENERATED
    if script_item is None:
        if not isinstance(script, dict) or not isinstance(script_items, list):
            raise HTTPException(409, "项目脚本数据损坏，无法安全编辑分镜")
        script_item = {"scene_number": scene_number}
        script_items.append(script_item)
        script["scenes"] = script_items
    if isinstance(script_item, dict):
        if not same_scene or not same_dialogue:
            # The saved causal chain belongs to the old shot. A manual edit
            # must not silently send its old motivation or action to the renderer.
            for field in ("precondition", "trigger", "obstacle", "single_action", "result_state"):
                script_item.pop(field, None)
        if "visual_description" in script_item:
            script_item["visual_description"] = scene.visual_description
        script_item.update(
            scene_number=scene_number,
            description=scene.visual_description,
            dialogue=scene.dialogue,
            speaker=scene.character_name,
            characters=visible_characters,
        )
        if "shot_spec" in request.model_fields_set:
            if request.shot_spec is None:
                script_item.pop("shot_spec", None)
            else:
                script_item["shot_spec"] = request.shot_spec.model_dump()
        if opening_hash:
            script_item["motion_track_opening_sha256"] = opening_hash
        else:
            script_item.pop("motion_track_opening_sha256", None)
        if "storyboard_audit" in script:
            from src.services.storyboard_skill import audit_storyboard
            if scene.visual_description != original_description:
                for key in ("camera", "location_id", "environment", "lighting", "blocking", "set_anchors"):
                    script_item.pop(key, None)
            elif existing_visible != visible_characters:
                script_item.pop("blocking", None)
            script["storyboard_audit"] = audit_storyboard(script_items, roster=script.get("characters"),
                                                          source=script.get("source_outline") or project.outline)
        # Compare the whole script atomically so two concurrent edits to different
        # shots cannot overwrite one another after the per-track check above.
        with db_session.no_autoflush:
            changed = db_session.query(Project).filter(
                Project.id == project_id, Project.script == old_script,
                Project.status != ProjectStatus.IN_PRODUCTION,
            ).update({Project.script: json.dumps(script, ensure_ascii=False)}, synchronize_session="fetch")
        if not changed:
            db_session.rollback()
            raise HTTPException(409, "分镜已更新或制作已开始，请刷新后再编辑")
    db_session.commit()
    return project
