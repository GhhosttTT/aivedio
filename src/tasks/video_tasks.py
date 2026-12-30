"""Video generation Celery tasks."""

import shutil
import os
import json
import hashlib
import re
import subprocess
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace
from math import ceil, gcd, isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from src.services.scene_context import current_scene
from src.config import settings
from src.database.database import get_db
from src.database.models import Character, Project, Scene, Task, TaskStatus
from src.services.draft_media_service import draft_fallback_enabled, get_draft_media_service
from src.services.generation_provider import (
    ImageGenerationRequest, VideoGenerationRequest, GenerationProviderError,
    GenerationCancelledError, get_generation_provider, release_generation_resources,
    _seedance_api_format, _seedance_model_is_10, _seedance_model_is_25,
    _seedance_model_supports_multimodal_references,
    _spatial_prompt_directive,
)
from src.services.image_workflow_graph import stage_seed
from src.services.comfyui_service import ComfyUIError, ComfyUIWaitTimeout, ComfyUIRecoverableWaitTimeout
from src.services.shot_complexity_service import NO_DIALOGUE_MARKERS
from src.services.generation_quality_policy import video_quality_budget, video_quality_pipeline, minimum_quality_passes
from src.services.video_review_validation import gate_passed
from src.services.generation_review import (
    GenerationReviewService,
    ReviewError,
    attach_platform_reference_gate,
    attach_video_aesthetic_gate,
    attach_video_character_distinctiveness_gate,
    attach_video_performance_gate,
    file_hash,
    is_valid_review_score,
    platform_video_score,
    write_report,
)
from src.services.generation_run_evidence import build_video_generation_evidence
from src.services.repair_queue import attach_repair_queue, build_repair_queue
from src.services.svd_service import SVDError, get_svd_service
from src.services.video_quality_metrics import (
    temporal_sample_evidence_error,
    video_boundary_continuity,
    video_candidate_metrics,
    video_continuity_reference_metrics,
    video_start_frame_reference_metrics,
    video_end_frame_reference_metrics,
    video_frame_reference_metrics,
    video_metrics_are_near_duplicate,
    video_motion_reference_metrics,
    video_technical_score,
)
from src.services.visual_style_assets import VisualStyleAssetService
from src.services.video_director_service import VideoDirectorService, VideoShotPlan, get_video_director_service
from src.services.local_face_identity_audit import audit_video_identity
from src.services.local_face_identity_repair import repair_video_identity
from src.services.local_video_engine_router import resolve_local_video_engine_routes
from src.services import ltx_union, motion_tracks, motion_track_review, pose_review, union_reference
from src.services.local_omni_provider import OmniArtifactError, prepare_omni_shot
from src.services.motion_reference_library import resolve_motion_reference
from src.services.spatial_control_assets import SpatialControlAssetService
from src.services.continuity_asset_pack import ContinuityAssetPackService
from src.services.video_output_contract import audit_video_output_contract, validate_sequence_request_plan
from src.services.sequence_plan import build_sequence_context, build_sequence_timeline, sequence_shots
from src.services.sequence_video_service import split_sequence_video
from src.services.sequence_timeline_audit import SequenceTimelineAuditService
from src.tasks.celery_app import celery_app, _broadcast_task_event
from src.utils.atomic_json import json_update_lock
from src.utils.logger import get_logger
from src.utils.media_publication import publish_artifacts, remove_temporary_file
from src.utils.storage import get_scene_video_path, is_diagnostic_media

logger = get_logger(__name__)


def _configured_video_provider_name(kwargs: dict | None = None) -> str:
    kwargs = kwargs or {}
    return str(kwargs.get("provider") or os.getenv("GENERATION_PROVIDER") or settings.GENERATION_PROVIDER).strip().lower()


def _sequence_duration_seconds(provider_name: str, kwargs: dict | None = None) -> float:
    """Resolve one duration for planning, provider submission, and splitting."""
    options = kwargs or {}
    explicit = options.get("sequence_duration_seconds")
    if explicit is None:
        explicit = options.get("SEQUENCE_DURATION_SECONDS")
    if explicit is None:
        explicit = options.get("duration_seconds")
    if explicit is None:
        explicit = options.get("DURATION_SECONDS")
    prefix = "SEEDANCE" if provider_name == "seedance_api" else "HTTP_VIDEO"
    if explicit is None:
        explicit = os.getenv(
            f"{prefix}_MULTI_SHOT_DURATION_SECONDS",
            getattr(settings, f"{prefix}_MULTI_SHOT_DURATION_SECONDS", 30),
        )
    try:
        if isinstance(explicit, bool):
            raise ValueError
        duration = float(explicit)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Sequence duration must be a number between 1 and 30 seconds") from exc
    if not isfinite(duration) or not 1.0 <= duration <= 30.0:
        raise ValueError("Sequence duration must be a number between 1 and 30 seconds")
    return round(duration, 3)


def _setting_enabled(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _sequence_level_multi_shot_enabled(provider_name: str, kwargs: dict | None = None) -> bool:
    """Resolve the same sequence-level switch used by the provider adapter.

    Task setup must agree with request construction: otherwise it can generate
    an end-frame asset or load only one scene's references while the provider
    is actually receiving a sequence-level multi-shot request.
    """
    if provider_name == "local_omni":
        return False
    options = kwargs or {}
    explicit_sequence = options.get("sequence_level_multi_shot")
    if explicit_sequence is None:
        explicit_sequence = options.get("SEQUENCE_LEVEL_MULTI_SHOT")
    explicit_multi = options.get("multi_shot")
    if explicit_multi is None:
        explicit_multi = options.get("MULTI_SHOT")
    prefix = "SEEDANCE" if provider_name == "seedance_api" else "HTTP_VIDEO"
    sequence_value = (
        explicit_sequence
        if explicit_sequence is not None
        else os.getenv(
            f"{prefix}_SEQUENCE_LEVEL_MULTI_SHOT",
            getattr(settings, f"{prefix}_SEQUENCE_LEVEL_MULTI_SHOT", False),
        )
    )
    multi_value = (
        explicit_multi
        if explicit_multi is not None
        else os.getenv(
            f"{prefix}_MULTI_SHOT",
            getattr(settings, f"{prefix}_MULTI_SHOT", False),
        )
    )
    return _setting_enabled(sequence_value) and _setting_enabled(multi_value)


def _reference_asset_evidence(role: str, value: str | None, index: int | None = None) -> dict | None:
    """Describe the exact reference bound to a provider request without copying media."""
    if not isinstance(value, str) or not value.strip():
        return None
    locator = value.strip()
    evidence = {"role": role, "index": index, "locator": locator[:1000]}
    if locator.startswith("data:"):
        evidence["kind"] = "data_url"
        evidence["locator"] = "data_url"
        evidence["sha256"] = hashlib.sha256(locator.encode("utf-8")).hexdigest()
    else:
        try:
            path = Path(locator)
            is_file = path.is_file()
        except (OSError, TypeError, ValueError):
            path = None
            is_file = False
        if is_file and path is not None:
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            evidence.update({"kind": "local_file", "sha256": digest.hexdigest(), "size": path.stat().st_size})
        else:
            evidence["kind"] = "remote_locator"
    return evidence


def _video_request_contract(request: VideoGenerationRequest, *, request_mode: str, sequence_level: bool) -> dict:
    """Capture the exact controls handed to a video provider."""
    shot_plan = request.shot_plan if isinstance(request.shot_plan, dict) else {}

    def fingerprint(value) -> str | None:
        if value is None:
            return None
        normalized = " ".join(str(value).split())
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest() if normalized else None

    shot_plan_fingerprint = hashlib.sha256(
        json.dumps(shot_plan, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest() if shot_plan else None
    quality_pipeline_fingerprint = hashlib.sha256(
        json.dumps(
            request.quality_pipeline,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest() if request.quality_pipeline else None
    spatial_contract = shot_plan.get("spatial_asset_pack") if isinstance(shot_plan.get("spatial_asset_pack"), dict) else {}
    raw_bindings = shot_plan.get("character_reference_bindings")
    character_bindings = [
        {
            "image_index": item.get("image_index"),
            "character_name": item.get("character_name"),
            "view": item.get("view"),
        }
        for item in (raw_bindings or [])
        if isinstance(item, dict)
    ]
    sequence_image_bindings = [
        {
            "image_index": item.get("image_index"),
            "role": item.get("role"),
            "scene_number": item.get("scene_number"),
            "character_names": list(item.get("character_names") or []),
        }
        for item in (shot_plan.get("sequence_image_bindings") or [])
        if isinstance(item, dict)
    ]
    sequence_audio_bindings = [
        {
            "audio_index": item.get("audio_index"),
            "scene_number": item.get("scene_number"),
        }
        for item in (shot_plan.get("sequence_audio_bindings") or [])
        if isinstance(item, dict)
    ]
    sequence_shot_contracts = [
        {
            "scene_number": shot.get("scene_number"),
            "scene_contract_hash": (
                shot.get("spatial_asset_pack", {}).get("scene_contract_hash")
                if isinstance(shot.get("spatial_asset_pack"), dict)
                else None
            ),
        }
        for shot in (shot_plan.get("shots") or [])
        if isinstance(shot, dict)
        and isinstance(shot.get("spatial_asset_pack"), dict)
    ]
    reference_assets = []
    for role, value in (
        ("reference_image", request.reference_image),
        ("end_image", request.end_image),
        ("continuity_reference_image", request.continuity_reference_image),
        ("extend_video", request.extend_video),
        ("audio_path", request.audio_path),
    ):
        item = _reference_asset_evidence(role, value)
        if item:
            reference_assets.append(item)
    for role, values in (
        ("reference_image", request.reference_images),
        ("reference_video", request.reference_videos),
        ("reference_audio", request.reference_audios),
    ):
        for index, value in enumerate(values or [], start=1):
            item = _reference_asset_evidence(role, value, index)
            if item:
                reference_assets.append(item)
    keyframe_assets = []
    for index, keyframe in enumerate(request.keyframe_images or [], start=1):
        if not isinstance(keyframe, dict):
            continue
        item = _reference_asset_evidence("keyframe_image", keyframe.get("path"), index)
        if item:
            item.update({
                "frame_index": keyframe.get("frame_index"),
                "strength": keyframe.get("strength"),
                "keyframe_role": keyframe.get("role"),
            })
            reference_assets.append(item)
            keyframe_assets.append(item)
    reference_images_by_index = {
        item.get("index"): item
        for item in reference_assets
        if item.get("role") == "reference_image" and item.get("index") is not None
    }
    identity_bindings = [
        {
            "image_index": item.get("image_index"),
            "character_name": item.get("character_name"),
            "view": item.get("view"),
            "reference_sha256": (
                reference_images_by_index.get(item.get("image_index"), {}).get("sha256")
            ),
        }
        for item in character_bindings
    ]
    character_identity_signature = None
    if identity_bindings:
        character_identity_signature = hashlib.sha256(
            json.dumps(
                identity_bindings,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
    dialogue = str(shot_plan.get("dialogue") or "").strip()
    dialogue_fingerprint = hashlib.sha256(
        " ".join(dialogue.split()).encode("utf-8")
    ).hexdigest() if dialogue else None
    audio_binding_mode = (
        "native_audio" if request.generate_audio
        else "reference_audio" if request.audio_path or request.reference_audios
        else "silent"
    )
    engine_assets = []
    for role, value in (
        ("workflow", request.workflow_path),
        ("workflow_bindings", request.bindings_path),
    ):
        item = _reference_asset_evidence(role, value)
        if item:
            engine_assets.append(item)
    contract = {
        "provider_request_version": 5,
        "request_mode": request_mode,
        "model": request.model,
        "resolution": request.resolution,
        "output_format": request.output_format,
        "duration_seconds": request.duration_seconds,
        "aspect_ratio": request.aspect_ratio,
        "width": request.width,
        "height": request.height,
        "fps": request.fps,
        "seed": request.seed,
        "motion_bucket_id": request.motion_bucket_id,
        "noise_aug_strength": request.noise_aug_strength,
        "quality_mode": request.quality_mode,
        "repair_action": request.repair_action,
        "quality_pipeline_fingerprint": quality_pipeline_fingerprint,
        "prompt_fingerprint": fingerprint(request.prompt),
        "negative_prompt_fingerprint": fingerprint(request.negative_prompt),
        "shot_plan_fingerprint": shot_plan_fingerprint,
        "multi_shot": bool(request.multi_shot),
        "sequence_level_multi_shot": bool(sequence_level),
        "generate_audio": bool(request.generate_audio),
        "audio_binding_mode": audio_binding_mode,
        "dialogue_fingerprint": dialogue_fingerprint,
        "return_last_frame": bool(request.return_last_frame),
        "camera_fixed": bool(request.camera_fixed),
        "watermark": bool(request.watermark),
        "draft": bool(request.draft),
        "has_reference_image": bool(request.reference_image or request.reference_images),
        "reference_video_count": len(request.reference_videos or []),
        "reference_audio_count": len(request.reference_audios or []),
        "keyframe_count": len(keyframe_assets),
        "keyframes": keyframe_assets,
        "reference_assets": reference_assets,
        "character_reference_binding_count": len(character_bindings),
        "character_reference_bindings": character_bindings,
        "character_identity_signature": character_identity_signature,
        "sequence_image_bindings": sequence_image_bindings,
        "sequence_audio_bindings": sequence_audio_bindings,
        "spatial_asset_pack": spatial_contract,
        "sequence_shot_contracts": sequence_shot_contracts,
        "local_engine_route": dict(request.local_engine_route or {}),
        "engine_assets": engine_assets,
    }
    if ltx_union.mode(shot_plan):
        contract["union_control"] = shot_plan.get("union_reference")
    tracks = motion_tracks.plan_tracks(shot_plan)
    if tracks:
        frames = motion_tracks.track_frame_count(request.duration_seconds, request.fps, settings.GENERATION_VIDEO_MAX_FRAMES)
        contract["motion_tracks"] = motion_tracks.track_signature(tracks, frames, request.width, request.height)
    encoded = json.dumps(contract, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    contract["contract_hash"] = hashlib.sha256(encoded).hexdigest()
    return contract


def _native_audio_enabled(provider_name: str, override=None) -> bool:
    """Resolve per-run native audio without dropping it during postprocess."""
    if provider_name == "local_omni":
        return _setting_enabled(override if override is not None else os.getenv(
            "LOCAL_OMNI_NATIVE_AUDIO", settings.LOCAL_OMNI_NATIVE_AUDIO
        ))
    if provider_name not in {"seedance_api", "http_video_api"}:
        return False
    if override is not None:
        return _setting_enabled(override)
    prefix = "SEEDANCE" if provider_name == "seedance_api" else "HTTP_VIDEO"
    return bool(getattr(settings, f"{prefix}_NATIVE_AUDIO", False))


def _apply_video_output_contract_repair(provider_name: str, provider_options: dict) -> dict:
    """Restore provider controls from the configured production contract."""
    if provider_name not in {"seedance_api", "http_video_api"}:
        return provider_options
    prefix = "SEEDANCE" if provider_name == "seedance_api" else "HTTP_VIDEO"
    repaired = dict(provider_options)
    for option, setting_name in (
        ("REQUEST_MODE", f"{prefix}_REQUEST_MODE"),
        ("MODEL", f"{prefix}_MODEL"),
        ("RESOLUTION", f"{prefix}_RESOLUTION"),
        ("OUTPUT_FORMAT", f"{prefix}_OUTPUT_FORMAT"),
        ("NATIVE_AUDIO", f"{prefix}_NATIVE_AUDIO"),
        ("RETURN_LAST_FRAME", f"{prefix}_RETURN_LAST_FRAME"),
    ):
        value = getattr(settings, setting_name, None)
        if value not in (None, ""):
            repaired[option] = value
    return repaired


def _preserve_generated_audio(
    provider_name: str,
    override=None,
    multimodal_refs: dict | None = None,
) -> bool:
    """Keep audio during normalization when native or reference audio is requested."""
    return _native_audio_enabled(provider_name, override) or bool(
        isinstance(multimodal_refs, dict) and multimodal_refs.get("audios")
    )


def _provider_task_state_is_ambiguous(video_generator) -> bool:
    """Prevent a draft fallback from duplicating an accepted remote job."""
    metadata = getattr(video_generator, "last_result_metadata", None)
    if not isinstance(metadata, dict) or not metadata.get("provider_task_id"):
        return False
    status = str(metadata.get("provider_status") or metadata.get("provider_task_status") or "").lower()
    return status not in {"failed", "error", "cancelled", "canceled", "expired"}


def _draft_fallback_allowed(error: Exception, video_generator) -> bool:
    """Allow placeholders only for failures before a quality decision exists."""
    if isinstance(error, (TypeError, AttributeError, ComfyUIWaitTimeout, ComfyUIRecoverableWaitTimeout,
                          GenerationCancelledError, ReviewError)):
        return False
    provider_options = getattr(video_generator, "provider_options", None)
    if isinstance(provider_options, dict):
        draft_requested = provider_options.get("DRAFT")
        draft_task_id = provider_options.get("DRAFT_TASK_ID")
        if not _setting_enabled(draft_requested) and not str(draft_task_id or "").strip():
            return False
    if _provider_task_state_is_ambiguous(video_generator):
        return False
    return draft_fallback_enabled()


def _frozen_spatial_contract_for_generation(db, project_id: int, scene_number: int) -> dict | None:
    """Load only a current frozen spatial contract for a production shot.

    A missing pack is left to the production-readiness gate so draft and
    legacy workflows remain usable. An existing but stale pack is different:
    silently using it would make the provider request disagree with the
    project's current script and character bible.
    """
    service = SpatialControlAssetService()
    if service.get_project_pack(project_id) is None:
        return None
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise ValueError(f"Project not found: {project_id}")
    scenes = db.query(Scene).filter(Scene.project_id == project_id).order_by(Scene.scene_number).all()
    characters = db.query(Character).filter(Character.project_id == project_id).all()
    validation = service.validate_project_pack(project, scenes, characters)
    if validation.get("status") != "valid":
        reasons = ", ".join(validation.get("stale") or [validation.get("status", "invalid")])
        raise ValueError(
            f"Frozen spatial asset pack is not current for project {project_id}: {reasons}. "
            "Re-freeze the spatial plan before generating video."
        )
    return service.get_scene_contract(project_id, scene_number)


def _frozen_continuity_contract_for_generation(db, project_id: int, scene_number: int) -> dict | None:
    service = ContinuityAssetPackService()
    if service.get_project_pack(project_id) is None:
        return None
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise ValueError(f"Project not found: {project_id}")
    scenes = db.query(Scene).filter(Scene.project_id == project_id).order_by(Scene.scene_number).all()
    validation = service.validate_project_pack(project, scenes)
    if validation.get("status") != "valid":
        reasons = ", ".join(validation.get("stale") or [validation.get("status", "invalid")])
        raise ValueError(
            f"Frozen continuity asset pack is not current for project {project_id}: {reasons}. "
            "Re-freeze continuity assets before generating video."
        )
    return service.get_scene_contract(project_id, scene_number)


def _configured_reference_limit(
    provider_name: str | None,
    suffix: str,
    default: int,
    model: str | None = None,
) -> int:
    """Resolve provider reference limits, including Ark 2.5's larger defaults."""
    prefix = {
        "seedance_api": "SEEDANCE",
        "http_video_api": "HTTP_VIDEO",
    }.get(provider_name, str(provider_name or "").upper())
    setting_name = f"{prefix}_{suffix}" if prefix else suffix
    value = os.getenv(setting_name)
    if value is not None:
        return max(0, int(value))
    configured = int(getattr(settings, setting_name, default))
    if provider_name == "seedance_api":
        effective_model = str(
            model
            or os.getenv("SEEDANCE_MODEL")
            or getattr(settings, "SEEDANCE_MODEL", "")
            or ""
        ).strip()
        is_25 = _seedance_model_is_25(effective_model)
        native_defaults = {
            "SEEDANCE_MAX_REFERENCE_IMAGES": 30,
            "SEEDANCE_MAX_REFERENCE_VIDEOS": 10,
            "SEEDANCE_MAX_REFERENCE_AUDIOS": 10,
        }
        if is_25 and configured == {"SEEDANCE_MAX_REFERENCE_IMAGES": 9,
                                    "SEEDANCE_MAX_REFERENCE_VIDEOS": 3,
                                    "SEEDANCE_MAX_REFERENCE_AUDIOS": 3}.get(setting_name):
            configured = native_defaults.get(setting_name, configured)
        if _seedance_model_is_10(effective_model) and configured == {
            "SEEDANCE_MAX_REFERENCE_IMAGES": 9,
            "SEEDANCE_MAX_REFERENCE_VIDEOS": 3,
            "SEEDANCE_MAX_REFERENCE_AUDIOS": 3,
        }.get(setting_name):
            configured = {
                "SEEDANCE_MAX_REFERENCE_IMAGES": 1,
                "SEEDANCE_MAX_REFERENCE_VIDEOS": 0,
                "SEEDANCE_MAX_REFERENCE_AUDIOS": 0,
            }.get(setting_name, configured)
    return max(0, configured)


def _select_reference_paths(paths: list[str], limit: int) -> list[str]:
    """Keep references spread across a sequence instead of only its opening shots."""
    unique = list(dict.fromkeys(str(path) for path in paths if str(path).strip()))
    if limit <= 0:
        return []
    if len(unique) <= limit:
        return unique
    if limit == 1:
        return [unique[0]]
    indices = [round(index * (len(unique) - 1) / (limit - 1)) for index in range(limit)]
    selected = []
    for index in indices:
        if unique[index] not in selected:
            selected.append(unique[index])
    return selected


def _bounded_multi_shot_plan(sequence_context: dict | None) -> list[dict]:
    """Convert bounded continuity context into a model-facing shot plan."""
    if not isinstance(sequence_context, dict):
        return []
    sequence_shots = sequence_context.get("sequence_shots")
    if isinstance(sequence_shots, list) and sequence_shots:
        source = [("sequence", shot) for shot in sequence_shots if isinstance(shot, dict)]
    else:
        source = [(key, sequence_context.get(key)) for key in ("previous", "current", "next")]
    shots = []
    spatial_contracts = sequence_context.get("spatial_contracts")
    spatial_contracts = spatial_contracts if isinstance(spatial_contracts, dict) else {}
    for key, shot in source:
        if not isinstance(shot, dict):
            continue
        payload = {
            "scene_number": shot.get("scene_number"),
            "role": shot.get("role") or "story_shot",
            "character": shot.get("character_name") or "",
            "visible_names": list(shot.get("visible_names") or []),
            "dialogue_speaker": shot.get("dialogue_speaker") or "",
            "offscreen_dialogue": shot.get("offscreen_dialogue") is True,
            "empty_insert": shot.get("empty_insert") is True,
            "visual": str(shot.get("visual_summary") or "")[:280],
            "dialogue": str(shot.get("dialogue") or "")[:180],
            "duration_seconds": shot.get("duration_seconds"),
            "transition": "continue from previous shot" if shots else "opening shot",
        }
        scene_contract = spatial_contracts.get(str(shot.get("scene_number")))
        if not isinstance(scene_contract, dict):
            scene_contract = spatial_contracts.get(shot.get("scene_number"))
        if isinstance(scene_contract, dict):
            payload["spatial_asset_pack"] = scene_contract
        shots.append(payload)
    return shots


def _continuity_metadata_path(video_path: str | Path) -> Path:
    return Path(video_path).with_suffix(".continuity.json")


def _provider_metadata_path(video_path: str | Path) -> Path:
    return Path(video_path).with_suffix(".provider.json")


def _write_json_sidecar(path: Path, data: dict) -> None:
    """Publish a JSON sidecar atomically so recovery never reads half a file."""
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(
            json.dumps(data, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _write_provider_metadata(video_path: str | Path, metadata: dict | None) -> str | None:
    if not isinstance(metadata, dict) or not metadata:
        return None
    payload = dict(metadata)
    media_path = Path(video_path)
    if media_path.is_file():
        try:
            payload["video_sha256"] = file_hash(media_path)
        except (OSError, ValueError):
            return None
    path = _provider_metadata_path(video_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json_sidecar(path, payload)
    return str(path)


def _write_sequence_manifest(path: str | Path, payload: dict) -> str:
    """Persist the source-sequence provenance after atomic scene splitting."""
    manifest_path = Path(path).with_suffix(".sequence.json")
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    _write_json_sidecar(manifest_path, payload)
    return str(manifest_path)


def _normalization_duration_for_provider(
    provider_name: str,
    request_mode: str | None,
    multi_shot: bool | None,
    shot_plan: VideoShotPlan,
    quality_report: dict | None,
    sequence_level_multi_shot: bool = False,
    source_path: str | Path | None = None,
    render_mode: str = "production",
) -> float:
    """Preserve provider-selected long-form duration for multi-shot/extend jobs."""
    if provider_name == "local_comfyui" and render_mode == "preview":
        return min(shot_plan.target_duration_seconds, settings.GENERATION_VIDEO_PREVIEW_SECONDS)
    if provider_name == "local_omni" and isinstance(quality_report, dict):
        metadata = quality_report.get("selected_provider_metadata")
        if isinstance(metadata, dict):
            seconds = metadata.get("requested_duration_seconds")
            if isinstance(seconds, (int, float)) and 1 <= seconds <= 30:
                return float(seconds)
    requested_mode = str(request_mode or "").strip().lower()
    long_form = bool(multi_shot) or requested_mode in {"multi_shot", "seedance_2_5", "2.5", "extend"}
    if provider_name == "seedance_api" and long_form and source_path:
        metrics = video_candidate_metrics(source_path)
        actual_duration = metrics.get("duration_seconds") if isinstance(metrics, dict) else None
        if isinstance(actual_duration, (int, float)) and float(actual_duration) > 0:
            return max(1.0, min(30.0, float(actual_duration)))
    if provider_name == "seedance_api" and long_form and isinstance(quality_report, dict):
        metadata = quality_report.get("selected_provider_metadata")
        if isinstance(metadata, dict):
            try:
                duration = float(
                    metadata.get("provider_duration_seconds")
                    or metadata.get("requested_duration_seconds")
                    or 0
                )
                if duration > 0:
                    return max(1.0, min(30.0, duration))
            except (TypeError, ValueError):
                pass
    if provider_name == "seedance_api" and sequence_level_multi_shot:
        return max(
            shot_plan.target_duration_seconds,
            min(30.0, float(getattr(settings, "SEEDANCE_MULTI_SHOT_DURATION_SECONDS", 30))),
        )
    return float(shot_plan.target_duration_seconds)


def _write_scene_continuity_metadata(video_path: str | Path, metadata: dict | None) -> str | None:
    """Persist a provider's public last-frame anchor beside the accepted clip."""
    if not isinstance(metadata, dict):
        return None
    last_frame = metadata.get("last_frame_url")
    last_frame_path = metadata.get("last_frame_path")
    if not (
        isinstance(last_frame, str) and last_frame.strip()
    ) and not (
        isinstance(last_frame_path, str) and Path(last_frame_path).is_file()
    ):
        return None
    path = _continuity_metadata_path(video_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        source_video_sha256 = file_hash(Path(video_path)) if Path(video_path).is_file() else None
    except (OSError, ValueError):
        source_video_sha256 = None
    _write_json_sidecar(path, {
        "last_frame_url": last_frame.strip() if isinstance(last_frame, str) and last_frame.strip() else None,
        "last_frame_path": last_frame_path if isinstance(last_frame_path, str) and Path(last_frame_path).is_file() else None,
        "source": metadata.get("endpoint"),
        "source_video_sha256": source_video_sha256,
    })
    return str(path)


def _read_scene_continuity_reference(video_path: str | Path) -> str | None:
    path = _continuity_metadata_path(video_path)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        current_video_sha256 = file_hash(Path(video_path))
    except (OSError, ValueError):
        return None
    if data.get("source_video_sha256") != current_video_sha256:
        return None
    local_path = data.get("last_frame_path")
    if isinstance(local_path, str) and Path(local_path).is_file():
        return local_path
    value = data.get("last_frame_url")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _extract_video_last_frame(video_path: str | Path) -> str | None:
    """Extract a local continuity anchor so Ark does not need an undocumented response field."""
    source = Path(video_path)
    if not source.is_file() or not shutil.which("ffmpeg"):
        return None
    output = source.with_name(f"{source.stem}.last_frame.png")
    temporary = output.with_name(f".{output.name}.part.png")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-sseof", "-0.08", "-i", str(source),
             "-frames:v", "1", str(temporary)],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if not temporary.is_file() or temporary.stat().st_size <= 0:
            return None
        temporary.replace(output)
        return str(output)
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        temporary.unlink(missing_ok=True)


def _uses_configured_video_provider(provider_name: str) -> bool:
    return provider_name != "local_comfyui" or bool(
        settings.COMFYUI_VIDEO_WORKFLOW_PATH
        or settings.COMFYUI_VIDEO_ENGINE_REGISTRY_PATH
    )


def _build_video_generator(
    scene: Scene,
    shot_plan: VideoShotPlan,
    provider_name: str,
    end_image: str | None,
    provider_options: dict | None = None,
    character_reference_bindings: list[dict] | None = None,
):
    if _uses_configured_video_provider(provider_name):
        return _ComfyVideoGenerator(
            scene,
            provider=get_generation_provider(provider_name),
            shot_plan=shot_plan,
            provider_options=provider_options,
            character_reference_bindings=character_reference_bindings,
        ).with_end_image(end_image)
    return get_svd_service()


def _aspect_ratio_for_size(width: int, height: int) -> str:
    if width <= 0 or height <= 0:
        return "unknown"
    divisor = gcd(width, height)
    return f"{width // divisor}:{height // divisor}"


def _append_terms(text: str | None, addition: str | None) -> str:
    parts = []
    seen = set()
    for value in (text, addition):
        for term in str(value or "").split(","):
            clean = term.strip()
            key = clean.lower()
            if clean and key not in seen:
                parts.append(clean)
                seen.add(key)
    return ", ".join(parts)


def _project_video_negative_prompt(scene: Scene, base_negative: str | None) -> str:
    project_id = getattr(scene, "project_id", None)
    if project_id is None:
        return base_negative or ""
    try:
        style_negative = VisualStyleAssetService().generation_negative_for_project(project_id)
    except Exception:
        style_negative = ""
    return _append_terms(base_negative, style_negative)


VIDEO_REPAIR_PROMPT_DIRECTIVES = {
    "lower_motion_and_regenerate_video": (
        "Keep the action controlled and cinematic: stable face, stable wardrobe, smooth continuous motion, "
        "no sudden camera jump, no identity drift, no body warping."
    ),
    "increase_motion_and_regenerate_video": (
        "Add a readable short-drama motion beat: clear body movement, visible reaction timing, subtle camera life, "
        "and no frozen still-image feeling."
    ),
    "regenerate_video_with_performance_direction": (
        "Strengthen short-drama acting performance: clear facial emotion readable on a phone screen, intentional eye line, "
        "visible reaction to dialogue, expressive but natural body language, and one readable action intent. "
        "When a locked scene keyframe is supplied, preserve its face, wardrobe, framing, lighting and opening composition exactly before motion begins."
    ),
    "refine_video_commercial_aesthetic": (
        "Repair the platform-reference gap against a premium Seed Dance-style vertical short-drama clip: "
        "make the first second scroll-stopping, keep the actor face intentionally cast and attractive, "
        "raise phone-frame value, improve set dressing and wardrobe polish, preserve premium lighting and clean color grade, "
        "stabilize temporal skin texture and micro-expression continuity, and keep the full motion commercially publishable."
    ),
    "refine_final_composition_finish": (
        "Unify the final episode finish: consistent exposure, skin tone, color grade, sharpness, subtitle integration, "
        "and one polished mobile short-drama look across all cuts."
    ),
}

VIDEO_REPAIR_NEGATIVE_DIRECTIVES = {
    "lower_motion_and_regenerate_video": (
        "identity drift, face morphing, body warping, flicker, random camera jump, unstable wardrobe"
    ),
    "increase_motion_and_regenerate_video": (
        "frozen still image, static pose only, lifeless motion, no body movement, slideshow"
    ),
    "regenerate_video_with_performance_direction": (
        "flat acting, dead eyes, unreadable emotion, no reaction to dialogue, stiff body language, random gesture"
    ),
    "refine_video_commercial_aesthetic": (
        "cheap filter, low-budget set, muddy lighting, washed-out color grade, cluttered frame, "
        "generic face casting, weak first impression, low mobile frame value, unfinished production design, "
        "unreadable face on phone screen, commercial aesthetic drop, waxy skin in motion, AI gloss, face morphing"
    ),
    "refine_final_composition_finish": (
        "exposure jump between cuts, skin tone mismatch, mixed color grade, sharpness mismatch, "
        "subtitle covering faces, unfinished generated-clip collage"
    ),
}


def _append_prompt_directive(text: str | None, directive: str | None) -> str:
    base = str(text or "").strip()
    addition = str(directive or "").strip()
    if not addition:
        return base
    if addition.lower() in base.lower():
        return base
    if not base:
        return addition
    return f"{base}. {addition}"


def _append_end_frame_target(prompt: str | None, end_frame_prompt: str | None) -> str:
    target = str(end_frame_prompt or "").strip()
    if not target:
        return prompt or ""
    return _append_prompt_directive(prompt, f"End frame target: {target}")


def _apply_video_repair_prompt(
    prompt: str | None,
    negative_prompt: str | None,
    repair_action: str | None,
) -> tuple[str, str]:
    if not repair_action:
        return prompt or "", negative_prompt or ""
    return (
        _append_prompt_directive(prompt, VIDEO_REPAIR_PROMPT_DIRECTIVES.get(repair_action)),
        _append_terms(negative_prompt, VIDEO_REPAIR_NEGATIVE_DIRECTIVES.get(repair_action)),
    )


class _ComfyVideoGenerator:
    def __init__(
        self,
        scene: Scene,
        provider=None,
        shot_plan: VideoShotPlan | None = None,
        reference_images: list[str] | None = None,
        reference_videos: list[str] | None = None,
        reference_audios: list[str] | None = None,
        provider_options: dict | None = None,
        character_reference_bindings: list[dict] | None = None,
    ):
        self.scene = scene
        self.provider = provider or get_generation_provider("local_comfyui")
        self.provider_options = dict(provider_options or {})
        self.shot_plan = shot_plan
        self.reference_images = list(reference_images or [])
        self.keyframe_images: list[dict] = []
        self.continuity_reference_image: str | None = None
        self.reference_videos = list(reference_videos or [])
        self.reference_audios = list(reference_audios or [])
        self.sequence_image_bindings: list[dict] = []
        self.sequence_audio_bindings: list[dict] = []
        self.sequence_context: dict | None = None
        self.character_reference_bindings = [
            dict(item) for item in (character_reference_bindings or []) if isinstance(item, dict)
        ]
        self.local_engine_routes: list[dict] = []
        self.local_engine_route_cursor = 0
        self.last_local_engine_route: dict | None = None
        self.local_preview = False

    def generate_video(
        self,
        image_path: str,
        output_path: str,
        num_frames: int,
        fps: int,
        motion_bucket_id: int,
        noise_aug_strength: float,
    ) -> str:
        active_route = self.provider_options.get("LOCAL_ENGINE_ROUTE")
        if self.local_engine_routes:
            active_route = self.local_engine_routes[
                self.local_engine_route_cursor % len(self.local_engine_routes)
            ]
            self.local_engine_route_cursor += 1
        active_route = dict(active_route) if isinstance(active_route, dict) else None
        self.last_local_engine_route = dict(active_route) if active_route else None
        route_supports_temporal = bool(
            not active_route or (active_route.get("capabilities") or {}).get("temporal_keyframes")
        )
        active_end_image = getattr(self, "end_image", None) if route_supports_temporal else None
        active_keyframes = list(self.keyframe_images) if route_supports_temporal else []
        conditioned_references = {
            "images": list(self.reference_images),
            "videos": list(self.reference_videos),
            "audios": list(self.reference_audios),
            "continuity_image": self.continuity_reference_image,
        }
        if (self.shot_plan and self.shot_plan.offscreen_dialogue
                and getattr(getattr(self.provider, "name", None), "value", "") == "local_comfyui"):
            # The dialogue is mixed during normalization. Do not animate the listener with it.
            conditioned_references["audios"] = []
        if active_route and self.shot_plan:
            conditioned_references = _bind_local_engine_conditioning(
                conditioned_references, self.shot_plan, active_route,
            )
        duration = (
            self.shot_plan.target_duration_seconds
            if self.shot_plan
            else max(1.0, num_frames / max(fps, 1))
        )
        union_mode = ltx_union.mode(self.shot_plan.as_dict()) if self.shot_plan else ""
        tracked = self.shot_plan and motion_tracks.plan_tracks(self.shot_plan.as_dict())
        if union_mode and not active_route:
            raise GenerationProviderError("Union Control 需要已注册的匹配引擎")
        if tracked and (not active_route or active_route.get("model_profile") != motion_tracks.PROFILE):
            raise GenerationProviderError("运动轨迹需要已注册的 LTX-2.5 Motion Track 引擎")
        independent = tracked or union_mode
        duration_override = "" if independent else self._provider_setting("DURATION_SECONDS", "")
        has_duration_override = bool(str(duration_override).strip())
        try:
            if has_duration_override:
                duration = max(1.0, min(30.0, float(duration_override)))
        except (TypeError, ValueError):
            raise GenerationProviderError("DURATION_SECONDS must be a number between 1 and 30")
        request_mode = str(self._provider_setting("REQUEST_MODE", "reference_to_video")).strip().lower()
        if independent:
            request_mode = "first_frame"
            fps = self.shot_plan.fps
        # A per-run value must override the provider default. This distinction
        # matters when the environment enables Seedance 2.5 multi-shot but a
        # caller explicitly selects ordinary reference-to-video for one shot.
        explicit_multi_shot = self.provider_options.get("MULTI_SHOT")
        mode_requests_multi_shot = request_mode in {"multi_shot", "seedance_2_5", "2.5"}
        multi_shot = (
            _setting_enabled(explicit_multi_shot)
            if explicit_multi_shot is not None
            else mode_requests_multi_shot
        )
        # The UI exposes the checkbox as an explicit per-run control. Do not
        # silently ignore it just because the mode selector still says
        # ``reference``; normalize only reference-like modes and preserve the
        # meaning of edit/extend requests.
        if independent and multi_shot:
            raise GenerationProviderError("运动轨迹和参考视频控制镜头不支持合并生成")
        if multi_shot and request_mode not in {"edit", "extend", "auto"}:
            request_mode = "multi_shot"
        if multi_shot and not has_duration_override:
            sequence_level_multi_shot = _setting_enabled(
                self._provider_setting("SEQUENCE_LEVEL_MULTI_SHOT", False)
            )
            if sequence_level_multi_shot:
                duration = max(
                    duration,
                    min(30.0, float(self._provider_setting("MULTI_SHOT_DURATION_SECONDS", 30))),
                )
        else:
            sequence_level_multi_shot = _setting_enabled(
                self._provider_setting("SEQUENCE_LEVEL_MULTI_SHOT", False)
            )
        sequence_request = multi_shot and sequence_level_multi_shot and self.shot_plan is not None
        shot_plan_payload = self.shot_plan.as_dict() if self.shot_plan else None
        if sequence_request:
            # The generator is initialized with the first scene. Its ending,
            # forbidden actions and actor directions do not apply to later shots.
            prompt = "Render the timed short-drama sequence. Follow each shot's cast and dialogue separately."
            negative_prompt = settings.GENERATION_QUALITY_NEGATIVE_APPEND
            shot_plan_payload = {
                "shot_role": "sequence", "target_duration_seconds": duration,
                "sequence_level": True, "multi_shot": True,
            }
        else:
            prompt = (self.shot_plan.director_prompt if self.shot_plan
                      else self.scene.image_prompt or self.scene.visual_description)
            if self.shot_plan:
                prompt = _append_end_frame_target(prompt, self.shot_plan.end_frame_prompt)
                spatial_directive = _spatial_prompt_directive(shot_plan_payload)
                if spatial_directive:
                    prompt = _append_prompt_directive(prompt, spatial_directive)
            negative_prompt = (self.shot_plan.negative_prompt if self.shot_plan
                               else settings.GENERATION_QUALITY_NEGATIVE_APPEND)
        pipeline = video_quality_pipeline(
            shot_plan_payload,
            getattr(self, "repair_action", None),
        )
        prompt = _append_prompt_directive(prompt, pipeline.prompt_directive)
        negative_prompt = _append_terms(negative_prompt, pipeline.negative_directive)
        prompt, negative_prompt = _apply_video_repair_prompt(
            prompt,
            negative_prompt,
            getattr(self, "repair_action", None),
        )
        negative_prompt = _project_video_negative_prompt(self.scene, negative_prompt)
        seed = stage_seed(
            self.scene.id,
            f"video:{Path(output_path).name}:{motion_bucket_id}:{noise_aug_strength:.4f}",
        )
        self.last_seed = seed
        if union_mode:
            if getattr(self.scene, "project_id", None) is not None:
                union_reference.require_project_source(self.scene.project_id, self.shot_plan.motion_reference_video)
            guide = union_reference.prepare(
                self.shot_plan.motion_reference_video, Path(output_path).parent, settings.GENERATION_WIDTH,
                settings.GENERATION_HEIGHT, self.shot_plan.num_frames, fps, duration,
            )
            if union_mode == "pose":
                pose_review.validate_guide(guide["path"], guide["visible_frames"], fps)
            shot_plan_payload["union_reference"] = {**guide, "mode": union_mode}
            conditioned_references["videos"] = [guide["path"]]
        spatial_contract = self.provider_options.get("SPATIAL_ASSET_PACK")
        if shot_plan_payload is not None and isinstance(spatial_contract, dict):
            shot_plan_payload = {
                **shot_plan_payload,
                "spatial_asset_pack": {
                    "planner_contract_version": spatial_contract.get("planner_contract_version"),
                    "required_control_types": spatial_contract.get("required_control_types") or [],
                    "project_signature": spatial_contract.get("project_signature"),
                    "scene_contract_hash": spatial_contract.get("scene_contract_hash"),
                    "source_hash": spatial_contract.get("source_hash"),
                    "spatial_plan_hash": spatial_contract.get("spatial_plan_hash"),
                    "control_references_hash": spatial_contract.get("control_references_hash"),
                    "turnaround_controls_hash": spatial_contract.get("turnaround_controls_hash"),
                },
            }
        continuity_contract = self.provider_options.get("CONTINUITY_ASSET_PACK")
        if shot_plan_payload is not None and isinstance(continuity_contract, dict):
            shot_plan_payload = {
                **shot_plan_payload,
                "continuity_asset_pack": {
                    "version": continuity_contract.get("version"),
                    "project_signature": continuity_contract.get("project_signature"),
                    "scene_contract_hash": continuity_contract.get("scene_contract_hash"),
                    "source_hash": continuity_contract.get("source_hash"),
                    "continuity_asset_hash": continuity_contract.get("continuity_asset_hash"),
                    "assets": continuity_contract.get("assets") or [],
                },
            }
        if shot_plan_payload is not None and self.sequence_context:
            shot_plan_payload = {**shot_plan_payload, "sequence_context": self.sequence_context}
        if shot_plan_payload is not None and self.character_reference_bindings:
            shot_plan_payload = {
                **shot_plan_payload,
                "character_reference_bindings": self.character_reference_bindings,
            }
        if shot_plan_payload is not None and self.sequence_image_bindings:
            shot_plan_payload = {
                **shot_plan_payload,
                "sequence_image_bindings": self.sequence_image_bindings,
            }
        if shot_plan_payload is not None and self.sequence_audio_bindings:
            shot_plan_payload = {
                **shot_plan_payload,
                "sequence_audio_bindings": self.sequence_audio_bindings,
            }
        if multi_shot and sequence_level_multi_shot and shot_plan_payload is not None:
            sequence_timeline = self.provider_options.get("SEQUENCE_TIMELINE")
            shot_plan_payload = {
                **shot_plan_payload,
                "multi_shot": True,
                "sequence_level": True,
                "shots": _bounded_multi_shot_plan(self.sequence_context),
            }
            if sequence_timeline is not None:
                validate_sequence_request_plan(
                    {**shot_plan_payload, "sequence_timeline": sequence_timeline}, sequence_level=True,
                )
                normalized_timeline = [
                    {
                        "scene_number": item["scene_number"],
                        "start_seconds": round(float(item["start_seconds"]), 3),
                        "end_seconds": round(float(item["end_seconds"]), 3),
                        "duration_seconds": round(
                            round(float(item["end_seconds"]), 3) - round(float(item["start_seconds"]), 3), 3
                        ),
                    }
                    for item in sequence_timeline
                ]
                if normalized_timeline:
                    requested_sequence_duration = round(float(duration), 3)
                    timeline_end = normalized_timeline[-1]["end_seconds"]
                    if timeline_end < requested_sequence_duration:
                        final_item = normalized_timeline[-1]
                        final_item["end_seconds"] = requested_sequence_duration
                        final_item["duration_seconds"] = round(
                            requested_sequence_duration - final_item["start_seconds"], 3
                        )
                    shot_plan_payload["sequence_timeline"] = normalized_timeline
                    for planned_shot, timing in zip(shot_plan_payload["shots"], normalized_timeline):
                        planned_shot["duration_seconds"] = timing["duration_seconds"]
                    timing_text = "; ".join(
                        f"scene {item['scene_number']} {item['start_seconds']:.3f}-{item['end_seconds']:.3f}s"
                        for item in normalized_timeline
                    )
                    prompt = (
                        f"{prompt}. Follow this exact sequence timing contract and make each scene a readable continuous beat: "
                        f"{timing_text}."
                    )
        elif multi_shot and shot_plan_payload is not None:
            shot_plan_payload = {
                **shot_plan_payload,
                "multi_shot": False,
                "sequence_level": False,
                "continuity_mode": "bounded_previous_current_next",
            }
        validate_sequence_request_plan(
            shot_plan_payload,
            sequence_level=sequence_level_multi_shot,
            expected_duration_seconds=duration if sequence_level_multi_shot else None,
        )
        provider_reference_images = self.reference_images
        if request_mode in {"first_frame", "first_last_frame"}:
            # Native Ark treats explicit frame roles as a mutually exclusive
            # contract. Character-sheet images belong to omni-reference mode;
            # forwarding them here changes a locked first/last-frame request
            # into an invalid multi-image task (or silently changes its mode).
            provider_reference_images = []
        provider_name = getattr(getattr(self.provider, "name", None), "value", "")
        # Track coordinates and Union references were validated on the project canvas.
        local_video_canvas = provider_name == "local_comfyui" and not independent
        if (local_video_canvas and self.local_preview and self.shot_plan and not independent
                and not multi_shot and not active_end_image and not active_keyframes
                and set(self.shot_plan.required_engine_capabilities or ()) <= {
                    "identity_reference", "motion_control", "performance_control"
                }
                and Path(settings.COMFYUI_VIDEO_WORKFLOW_PATH).name == "comfyui_workflow_wan22_ti2v_5b.json"):
            from src.services.screen_direction import screen_preview_motion
            motion = screen_preview_motion(self.scene.visual_description or "", self.shot_plan.visible_character_count)
            if motion:
                prompt = _append_prompt_directive(motion[0], _spatial_prompt_directive(shot_plan_payload))
                prompt = _append_prompt_directive(prompt, pipeline.prompt_directive)
                negative_prompt = _project_video_negative_prompt(
                    self.scene, _append_terms(motion[1], pipeline.negative_directive)
                )
                # Return to the opening pose after the gesture. Only the isolated preview
                # uses this constraint. Final shots always need their approved ending.
                active_end_image = image_path
        if (local_video_canvas and self.local_preview and self.shot_plan and not multi_shot
                and not active_end_image and not active_keyframes
                and Path(settings.COMFYUI_VIDEO_WORKFLOW_PATH).name == "comfyui_workflow_wan22_ti2v_5b.json"
                and not self.shot_plan.offscreen_dialogue
                and str(self.scene.dialogue or "").strip().lower() not in NO_DIALOGUE_MARKERS):
            from src.services.screen_direction import dialogue_preview_motion
            motion = dialogue_preview_motion(self.scene.visual_description or "", self.shot_plan.visible_character_count)
            if motion:
                prompt = _append_prompt_directive(motion[0], _spatial_prompt_directive(shot_plan_payload))
                prompt = _append_prompt_directive(prompt, pipeline.prompt_directive)
                negative_prompt = _append_terms(motion[1], pipeline.negative_directive)
        if (local_video_canvas and self.local_preview and self.shot_plan and not sequence_request
                and self.shot_plan.offscreen_dialogue):
            # The compact screen-action preview may have replaced the full director prompt.
            if "Offscreen dialogue" not in prompt:
                instruction = ("Empty insert. No people enter." if self.shot_plan.empty_insert else
                               "Only the silent listener reacts, lips closed.")
                prompt = f"Offscreen dialogue. {instruction} {prompt}"
                negative_prompt = _append_terms(negative_prompt, "talking, moving lips, extra faces")
        workflow = (active_route.get("workflow_path") if active_route else self._provider_setting("WORKFLOW_PATH", "")) or None
        video_width, video_height = settings.GENERATION_WIDTH, settings.GENERATION_HEIGHT
        sampling = pipeline.as_dict()
        if local_video_canvas:
            video_width, video_height, steps = settings.video_sampling(workflow)
            sampling = {**sampling, "video_steps": steps, "video_cfg": settings.GENERATION_VIDEO_CFG}
        request = VideoGenerationRequest(
            prompt=prompt,
            negative_prompt=negative_prompt,
            reference_image=image_path,
            end_image=active_end_image,
            keyframe_images=active_keyframes or None,
            reference_images=conditioned_references["images"] if provider_reference_images else None,
            continuity_reference_image=conditioned_references.get("continuity_image"),
            reference_videos=(None if request_mode == "extend" else conditioned_references["videos"] or None),
            extend_video=(conditioned_references["videos"][0] if request_mode == "extend" and conditioned_references["videos"] else None),
            reference_audios=conditioned_references["audios"] or None,
            audio_path=(conditioned_references["audios"][0] if conditioned_references["audios"] else None),
            generate_audio=_setting_enabled(self._provider_setting("NATIVE_AUDIO", False)),
            return_last_frame=_setting_enabled(self._provider_setting("RETURN_LAST_FRAME", True)),
            camera_fixed=_setting_enabled(self._provider_setting("CAMERA_FIXED", False)),
            watermark=_setting_enabled(self._provider_setting("WATERMARK", False)),
            output_format=self._provider_setting("OUTPUT_FORMAT", "") or None,
            resolution=self._provider_setting("RESOLUTION", "") or None,
            model=self._provider_setting("MODEL", "") or None,
            workflow_path=workflow,
            bindings_path=(active_route.get("bindings_path") if active_route else self._provider_setting("BINDINGS_PATH", "")) or None,
            local_engine_route=active_route,
            request_mode=request_mode,
            draft=_setting_enabled(self._provider_setting("DRAFT", False)),
            draft_task_id=self._provider_setting("DRAFT_TASK_ID", "") or None,
            multi_shot=multi_shot,
            shot_plan=shot_plan_payload,
            output_path=output_path,
            duration_seconds=duration,
            width=video_width,
            height=video_height,
            aspect_ratio=_aspect_ratio_for_size(video_width, video_height),
            fps=fps,
            seed=seed,
            motion_bucket_id=motion_bucket_id,
            noise_aug_strength=noise_aug_strength,
            quality_mode=settings.GENERATION_QUALITY_PROFILE,
            repair_action=getattr(self, "repair_action", None),
            quality_pipeline=sampling,
            local_task_id=self.provider_options.get("LOCAL_TASK_ID"),
            resume_from_task_id=self.provider_options.get("RESUME_FROM_TASK_ID"),
            progress_callback=self.provider_options.get("PROGRESS_CALLBACK"),
            cancellation_check=self.provider_options.get("CANCELLATION_CHECK"),
        )
        if getattr(getattr(self.provider, "name", None), "value", None) == "local_omni":
            request = prepare_omni_shot(request)
        result = self.provider.generate_video(request)
        self.last_result_metadata = dict(result.metadata or {})
        request_contract = _video_request_contract(
            request,
            request_mode=request_mode,
            sequence_level=sequence_level_multi_shot,
        )
        self.last_result_metadata["request_contract"] = request_contract
        self.last_result_metadata["request_contract_hash"] = request_contract["contract_hash"]
        return result.output_path

    def with_end_image(self, end_image: str | None):
        self.end_image = end_image
        return self

    def with_keyframe_images(self, keyframes: list[dict] | None):
        self.keyframe_images = [dict(item) for item in (keyframes or []) if isinstance(item, dict)]
        return self

    def with_repair_action(self, repair_action: str | None):
        self.repair_action = repair_action
        return self

    def with_local_engine_routes(self, routes: list[dict] | None):
        self.local_engine_routes = [
            dict(route) for route in (routes or []) if isinstance(route, dict)
        ]
        self.local_engine_route_cursor = 0
        return self

    def with_multimodal_references(
        self,
        *,
        images: list[str] | None = None,
        videos: list[str] | None = None,
        audios: list[str] | None = None,
        continuity_image: str | None = None,
        sequence_image_bindings: list[dict] | None = None,
        sequence_audio_bindings: list[dict] | None = None,
    ):
        """Attach Seedance-style references without changing local workflows."""
        self.reference_images = list(images or [])
        self.reference_videos = list(videos or [])
        self.reference_audios = list(audios or [])
        self.continuity_reference_image = continuity_image
        self.sequence_image_bindings = [
            dict(item) for item in (sequence_image_bindings or []) if isinstance(item, dict)
        ]
        self.sequence_audio_bindings = [
            dict(item) for item in (sequence_audio_bindings or []) if isinstance(item, dict)
        ]
        return self

    def with_continuity_reference(self, image: str | None):
        self.continuity_reference_image = image
        return self

    def with_sequence_context(self, context: dict | None):
        self.sequence_context = context
        return self

    def with_character_reference_bindings(self, bindings: list[dict] | None):
        self.character_reference_bindings = [
            dict(item) for item in (bindings or []) if isinstance(item, dict)
        ]
        return self

    def _provider_setting(self, suffix: str, default):
        if suffix.lower() in {key.lower() for key in self.provider_options}:
            for key, value in self.provider_options.items():
                if key.lower() == suffix.lower():
                    return value
        provider_name = getattr(getattr(self.provider, "name", None), "value", "")
        if provider_name == "local_comfyui" and self.shot_plan and ltx_union.independent_shot(self.shot_plan.as_dict()):
            return {"REQUEST_MODE": "first_frame", "RETURN_LAST_FRAME": False}.get(suffix, default)
        if provider_name == "local_omni":
            if suffix == "NATIVE_AUDIO":
                return _native_audio_enabled(provider_name)
            return {"REQUEST_MODE": "first_frame", "RETURN_LAST_FRAME": False}.get(suffix, default)
        prefix = "SEEDANCE" if provider_name == "seedance_api" else "HTTP_VIDEO"
        environment_name = f"{prefix}_{suffix}"
        if environment_name in os.environ:
            return os.environ[environment_name]
        return getattr(settings, f"{prefix}_{suffix}", default)

    def release_generation_resources(self):
        release_generation_resources(self.provider)


def _candidate_video_path(final_path: str | Path, index: int) -> str:
    path = Path(final_path)
    return str(path.with_name(f"{path.stem}.candidate_{index:02d}{path.suffix}"))


def _video_variant_params(base_motion: int, base_noise: float, index: int) -> tuple[int, float]:
    motion_offsets = [0, -12, 12, -24, 24, -36, 36, -48]
    noise_offsets = [0.0, 0.01, -0.005, 0.02, -0.01, 0.03, -0.015, 0.04]
    offset_index = (index - 1) % len(motion_offsets)
    motion = max(1, min(255, base_motion + motion_offsets[offset_index]))
    noise = max(0.0, min(1.0, base_noise + noise_offsets[offset_index]))
    return motion, noise


def _refined_video_base_params(motion: int, noise: float) -> tuple[int, float]:
    return max(1, int(motion * 0.72)), max(0.0, round(noise * 0.6, 4))


def _apply_video_repair_action(
    motion_bucket_id: int,
    noise_aug_strength: float,
    repair_action: str | None,
) -> tuple[int, float]:
    if repair_action == "lower_motion_and_regenerate_video":
        return (
            max(1, min(255, int(motion_bucket_id * 0.58))),
            max(0.0, min(1.0, round(noise_aug_strength * 0.45, 4))),
        )
    if repair_action == "increase_motion_and_regenerate_video":
        return (
            max(1, min(255, int(motion_bucket_id * 1.22))),
            max(0.0, min(1.0, round(max(noise_aug_strength * 1.15, noise_aug_strength + 0.006), 4))),
        )
    if repair_action == "regenerate_video_with_performance_direction":
        return (
            max(1, min(255, int(motion_bucket_id * 1.08))),
            max(0.0, min(1.0, round(max(noise_aug_strength * 1.08, noise_aug_strength + 0.004), 4))),
        )
    if repair_action == "refine_video_commercial_aesthetic":
        return (
            max(1, min(255, int(motion_bucket_id * 0.86))),
            max(0.0, min(1.0, round(max(noise_aug_strength * 0.65, noise_aug_strength - 0.008), 4))),
        )
    if repair_action == "refine_final_composition_finish":
        return (
            max(1, min(255, int(motion_bucket_id * 0.88))),
            max(0.0, min(1.0, round(max(noise_aug_strength * 0.78, noise_aug_strength - 0.003), 4))),
        )
    return motion_bucket_id, noise_aug_strength


def _scene_review_payload(scene: Scene, project_id: int | None = None, db=None) -> dict:
    visible_characters = []
    character_sheet_contract = {"prompt": "", "negative": "", "references": [], "identity_contrast_matrix": {}}
    style_service = VisualStyleAssetService()
    front_reference = None
    if project_id is not None and db is not None:
        from src.tasks.image_tasks import _character_sheet_generation_contract, _visible_character_payload
        visible_characters = _visible_character_payload(scene, project_id, db)
        character_sheet_contract = _character_sheet_generation_contract(visible_characters)
        if settings.FACE_IDENTITY_AUDIT_ENABLED and len(visible_characters) == 1:
            view = visible_characters[0].get("turnaround_reference") or {}
            if view.get("view") in {"side", "three_quarter_left", "three_quarter_right",
                                    "expression_intense", "expression_neutral"}:
                from src.tasks.image_tasks import _visual_character, _turnaround_control_for_character
                character = _visual_character(scene, project_id, db)
                if character:
                    front = _turnaround_control_for_character(character, project_id, "front")
                    front_reference = (front or {}).get("path")
    shot_aesthetic_profile = style_service.shot_aesthetic_profile(
        scene,
        visible_count=len(visible_characters),
    )
    shot_spec = getattr(scene, "shot_spec", None)
    return {
        "scene_number": scene.scene_number,
        "description": scene.visual_description,
        "dialogue": scene.dialogue,
        "image_prompt": scene.image_prompt,
        "expected_image": scene.image_path,
        "story_contract": _current_scene_story_contract(scene, project_id, db)
        if db is not None and project_id is not None else {},
        "shot_spec": shot_spec if isinstance(shot_spec, dict) else None,
        "visible_characters": visible_characters,
        "character_sheet_contract": character_sheet_contract["prompt"],
        **({"front_identity_reference": front_reference} if front_reference else {}),
        "character_sheet_references": character_sheet_contract["references"],
        "identity_contrast_matrix": character_sheet_contract["identity_contrast_matrix"],
        "platform_aesthetic_contract": style_service.platform_aesthetic_contract(project_id),
        "shot_aesthetic_profile": shot_aesthetic_profile,
    }


def _visible_characters_for_scene(scene: Scene, project_id: int, db) -> list[dict]:
    from src.tasks.image_tasks import _visible_character_payload
    return _visible_character_payload(scene, project_id, db)


def _attach_face_identity_evidence(metrics: dict, video_path: str, reference: str | None,
                                   scene_payload: dict, shot_plan: dict | None) -> None:
    """Apply face evidence only to single-subject reaction shots where a face is expected."""
    if not settings.FACE_IDENTITY_AUDIT_ENABLED or not isinstance(shot_plan, dict):
        return
    if len(scene_payload.get("visible_characters") or []) != 1:
        return
    role = str(shot_plan.get("shot_role") or "").lower()
    framing = str(shot_plan.get("framing") or "").lower()
    if role not in {"emotion_reaction", "dialogue_reaction", "dialogue", "close_up"} or not any(
        term in framing for term in ("close", "medium", "近景", "特写", "中景")
    ):
        return
    audit = audit_video_identity(video_path, reference)
    front = scene_payload.get("front_identity_reference")
    if front and front != reference and audit.get("status") == "passed":
        baseline = audit_video_identity(video_path, front)
        if baseline.get("status") != "passed":
            audit = {**baseline, "view_audit": audit, "error": "Front identity check: " +
                     str(baseline.get("error") or baseline.get("status"))}
        else:
            audit = {**audit, "front_similarity_p10": baseline.get("similarity_p10")}
    metrics["face_identity_audit"] = audit


def _current_scene_story_contract(scene: Scene, project_id: int, db) -> dict:
    """Use saved story fields only when they still describe this scene."""
    project = db.query(Project).filter(Project.id == project_id).first()
    item = current_scene(scene, project, require_description=True)
    return {key: item[key] for key in ("precondition", "trigger", "obstacle", "single_action", "result_state", "speaker")
            if isinstance(item.get(key), str) and item[key].strip()}


def _preview_scene_signature(scene: Scene) -> str:
    from src.services.local_previews import scene_signature
    return scene_signature(scene)


@celery_app.task(bind=True, name="preview_scene_video", autoretry_for=(), max_retries=0)
def preview_scene_video_task(self, project_id: int, scene_id: int, scene_signature: str, *, managed=False) -> dict:
    """Only the current reservation may start a managed GPU job."""
    from celery.exceptions import Ignore
    from src.services import preview_jobs

    job_id = self.request.id
    if not managed:
        return _render_local_preview(self, project_id, scene_id, scene_signature)
    with preview_jobs.worker_claim(project_id, scene_id, job_id, scene_signature) as granted:
        if not granted:
            raise Ignore()
        try:
            result = _render_local_preview(self, project_id, scene_id, scene_signature)
        except Exception:
            preview_jobs.finish(project_id, scene_id, job_id, "failed")
            raise
        preview_jobs.finish(project_id, scene_id, job_id, "completed")
        return result


def _render_local_preview(self, project_id: int, scene_id: int, scene_signature: str) -> dict:
    """Render an isolated, unapproved preview without changing project assets."""
    from src.services.preview_jobs import trial_path

    db = next(get_db())
    try:
        scene = db.query(Scene).filter(Scene.id == scene_id, Scene.project_id == project_id).first()
        if not scene:
            raise ValueError("分镜关键帧不存在，请先生成关键帧")
        if _preview_scene_signature(scene) != scene_signature:
            raise ValueError("分镜或关键帧已更新，请重新提交预览")
        from src.services.local_previews import preview_opening
        opening = str(preview_opening(scene))
        visible = _visible_characters_for_scene(scene, project_id, db)
        plan = VideoDirectorService(provider="local_comfyui").plan_scene(
            scene, project_id, visible, story_contract=_current_scene_story_contract(scene, project_id, db),
        )
        if not getattr(scene, "audio_path", None) and not ltx_union.independent_scene(scene):
            seconds = _normalization_duration_for_provider("local_comfyui", None, False, plan, {}, render_mode="preview")
            if 0 < seconds < plan.target_duration_seconds:
                frames = 4 * ceil((seconds * plan.fps - 1) / 4) + 1
                plan = replace(plan, target_duration_seconds=seconds, num_frames=min(plan.num_frames, frames))
        self.update_state(state="PROGRESS", meta={"stage": "rendering"})
        destination = trial_path(project_id, scene_id, self.request.id)
        destination.parent.mkdir(parents=True, exist_ok=True)
        from src.services.local_previews import TrialChromaRejected, TrialVideoRejected, record_preview, validate_trial_video
        with TemporaryDirectory(dir=destination.parent, prefix=".trial-") as workspace:
            staged = Path(workspace) / destination.name
            generator = _ComfyVideoGenerator(scene, shot_plan=plan)
            generator.local_preview = True
            try:
                result = generator.generate_video(
                    image_path=opening, output_path=str(staged), num_frames=plan.num_frames,
                    fps=plan.fps, motion_bucket_id=plan.motion_bucket_id,
                    noise_aug_strength=plan.noise_aug_strength,
                )
            finally:
                try:
                    generator.release_generation_resources()
                except Exception as exc:
                    logger.warning("Could not release ComfyUI preview resources: {}", exc)
            if Path(result).resolve() != staged or staged.is_symlink() or not staged.is_file() or not staged.stat().st_size:
                raise ValueError("试拍视频未写入当前项目")
            digest = file_hash(staged)
            rejection = None
            try:
                validate_trial_video(staged)
            except TrialVideoRejected as exc:
                rejection = exc
            db.expire_all()
            current = db.query(Scene).filter(Scene.id == scene_id, Scene.project_id == project_id).first()
            if not current or _preview_scene_signature(current) != scene_signature:
                raise ValueError("分镜或关键帧已更新，本次预览已过期")
            if staged.is_symlink() or file_hash(staged) != digest:
                raise ValueError("试拍视频在检查期间发生变化，请重试")
            record_preview(staged, scene_signature, rejection=str(rejection) if rejection else "",
                           trimmable=isinstance(rejection, TrialChromaRejected),
                           trim_frames=rejection.trim_frames if isinstance(rejection, TrialChromaRejected) else None)
            # A catalog reader discovers a take by MP4 name. Publish the sidecar first.
            publish_artifacts([
                (staged.with_suffix(".source.json"), destination.with_suffix(".source.json")),
                (staged, destination),
            ], description="inspected preview")
            if rejection:
                raise rejection
        return {"video_path": str(destination), "scene_id": scene_id, "reviewed": False}
    finally:
        db.close()


def _multimodal_references_for_scene(
    scene: Scene,
    project_id: int,
    db,
    provider_name: str | None = None,
    model: str | None = None,
) -> dict[str, object]:
    """Build deterministic references for providers that support multimodality.

    The approved keyframe is always first. Frozen character-sheet views follow
    it, so an external provider can bind the scene layout as ``Image1`` and
    identity anchors as ``Image2...``. The previous accepted shot is supplied
    as a motion/continuity reference when available; local providers simply
    ignore the extra fields.
    """
    if provider_name == "local_omni" or (
        provider_name == "local_comfyui" and ltx_union.independent_scene(scene)
    ):
        # The approved first frame is already passed as reference_image.
        return {"images": [], "videos": [], "audios": [], "continuity_image": None}
    scene_payload = _scene_review_payload(scene, project_id, db)
    supports_multimodal = (
        provider_name != "seedance_api"
        or _seedance_model_supports_multimodal_references(model)
    )
    images = [str(scene.image_path)] if scene.image_path else []
    for item in scene_payload.get("character_sheet_references", []):
        path = item.get("path") if isinstance(item, dict) else None
        if path and path not in images and Path(path).is_file():
            images.append(path)

    previous = db.query(Scene).filter(
        Scene.project_id == project_id,
        Scene.scene_number < scene.scene_number,
        Scene.video_path.isnot(None),
    ).order_by(Scene.scene_number.desc()).first()
    videos = []
    if supports_multimodal and previous and previous.video_path:
        previous_video = str(previous.video_path)
        local_video = Path(previous_video).is_file()
        media_template = str(
            os.getenv("SEEDANCE_MEDIA_URL_TEMPLATE")
            or getattr(settings, "SEEDANCE_MEDIA_URL_TEMPLATE", "")
            or ""
        ).strip()
        seedance_endpoint = str(
            os.getenv("SEEDANCE_ENDPOINT")
            or getattr(settings, "SEEDANCE_ENDPOINT", "")
            or ""
        ).strip()
        native_ark = (
            provider_name == "seedance_api"
            and _seedance_api_format(seedance_endpoint) in {
                "ark", "ark_v3", "volcengine", "volcengine_v3",
            }
        )
        if (
            native_ark
            and local_video
            and not media_template
        ):
            logger.warning(
                "Skipping local previous-shot video reference for native Seedance; "
                "configure SEEDANCE_MEDIA_URL_TEMPLATE to send motion references"
            )
        elif local_video or previous_video.startswith(("http://", "https://", "asset://")):
            videos = [previous_video]
    continuity_image = (
        _read_scene_continuity_reference(previous.video_path)
        if supports_multimodal and previous and previous.video_path
        else None
    )
    # Older clips and non-Ark providers may not have persisted a continuity
    # sidecar. Extract the accepted clip's actual tail frame on demand so a
    # later shot does not silently lose its visual anchor after a restart.
    if supports_multimodal and not continuity_image and previous and previous.video_path and Path(previous.video_path).is_file():
        continuity_image = _extract_video_last_frame(previous.video_path)
        if continuity_image:
            _write_scene_continuity_metadata(
                previous.video_path,
                {"last_frame_path": continuity_image, "source": "local_ffmpeg_fallback"},
            )
    audios = (
        [str(scene.audio_path)]
        if supports_multimodal and scene.audio_path and Path(scene.audio_path).is_file()
        else []
    )
    if not supports_multimodal:
        # Seedance 1.0 accepts a single image/frame contract, not the
        # 2.x omni-reference roles. It can still follow multi-shot narrative
        # instructions in the prompt, so keep that control surface while
        # retaining only the approved keyframe for the native input contract.
        images = images[:1]
    return {
        "images": images[: max(1, _configured_reference_limit(provider_name, "MAX_REFERENCE_IMAGES", 9, model))],
        "continuity_image": continuity_image,
        "videos": videos[: _configured_reference_limit(provider_name, "MAX_REFERENCE_VIDEOS", 3, model)],
        "audios": audios[: _configured_reference_limit(provider_name, "MAX_REFERENCE_AUDIOS", 3, model)],
    }


def _bind_local_engine_conditioning(
    references: dict[str, object],
    shot_plan: VideoShotPlan,
    route: dict | None,
) -> dict[str, object]:
    """Bind specialized local engines to explicit, model-facing conditions.

    A previous accepted clip is useful for continuity, but it is not a valid
    motion-driving performance for the current shot. Driven models therefore
    require an explicitly approved shot-level asset instead of silently reusing
    the previous scene's video.
    """
    if not isinstance(route, dict):
        return references
    result = {
        **references,
        "images": list(references.get("images") or []),
        "videos": list(references.get("videos") or []),
        "audios": list(references.get("audios") or []),
    }
    profile = str(route.get("model_profile") or "").strip().lower()
    requested = set(route.get("requested_capabilities") or [])

    union_mode = ltx_union.mode(shot_plan.as_dict())
    if union_mode or profile in ltx_union.PROFILES.values():
        if profile != ltx_union.PROFILES.get(union_mode) or "motion_control" not in requested:
            raise ValueError("Union Control 需要已注册的匹配引擎")
        if not shot_plan.motion_reference_video or not Path(shot_plan.motion_reference_video).is_file():
            raise ValueError("Union Control 需要明确指定可用的动作驱动视频")
        return {"images": [], "videos": [shot_plan.motion_reference_video], "audios": [], "continuity_image": None}

    offscreen = getattr(shot_plan, "offscreen_dialogue", False) is True
    if offscreen:
        if profile == "hunyuanvideo_avatar":
            raise ValueError("An audio-driven avatar cannot deliver an offscreen line on a silent listener")
        result["audios"] = []
    audio_reference = "" if offscreen else str(shot_plan.performance_reference_audio or "").strip()
    if audio_reference:
        if not Path(audio_reference).is_file():
            raise ValueError(f"Performance reference audio does not exist: {audio_reference}")
        result["audios"] = [audio_reference]

    if profile == "hunyuanvideo_avatar" and "performance_control" in requested:
        if not result["audios"]:
            raise ValueError(
                "HunyuanVideo-Avatar performance shot requires generated dialogue audio "
                "or shot_spec.performance_reference_audio"
            )

    if (
        profile in {"wan_2_2_animate", "hunyuan_custom"}
        and (
            "motion_control" in requested
            or (profile == "wan_2_2_animate" and "performance_control" in requested)
        )
    ):
        motion_reference = str(shot_plan.motion_reference_video or "").strip()
        if not motion_reference:
            raise ValueError(
                f"{profile} motion-controlled shot requires shot_spec.motion_reference_video; "
                "the previous shot cannot be used as a driving performance"
            )
        if not Path(motion_reference).is_file():
            raise ValueError(f"Motion reference video does not exist: {motion_reference}")
        result["videos"] = [motion_reference]

    if profile == "hunyuan_custom" and "performance_control" in requested:
        if not result["audios"] and not shot_plan.motion_reference_video:
            raise ValueError(
                "HunyuanCustom performance shot requires dialogue/performance audio or an explicit motion reference video"
            )
    return result


def _resolve_shot_motion_reference(
    shot_plan: VideoShotPlan,
    manifest_path: str | None,
) -> VideoShotPlan:
    """Attach an approved library clip only when an action contract requires it."""
    if motion_tracks.plan_tracks(shot_plan.as_dict()) or str(shot_plan.motion_reference_video or "").strip():
        return shot_plan
    if "motion_control" not in set(shot_plan.required_engine_capabilities or []):
        return shot_plan
    selection = resolve_motion_reference(manifest_path, shot_plan=shot_plan.as_dict())
    if selection is None:
        return shot_plan
    return replace(
        shot_plan,
        motion_reference_video=selection.path,
        motion_reference_source=selection.as_dict(),
    )


def _character_reference_bindings_for_scene(
    scene: Scene,
    project_id: int,
    db,
    multimodal_refs: dict[str, object],
) -> list[dict]:
    """Bind approved character-sheet files to the exact provider image index."""
    return _character_reference_bindings_for_scenes(
        [scene], project_id, db, multimodal_refs,
    )


def _character_reference_bindings_for_scenes(
    scenes: list[Scene],
    project_id: int,
    db,
    multimodal_refs: dict[str, object],
) -> list[dict]:
    """Bind all sequence character-sheet files to exact provider image indexes."""
    image_paths = [str(path) for path in (multimodal_refs.get("images") or [])]
    if len(image_paths) < 2:
        return []
    bindings = []
    seen: set[tuple[int, str]] = set()
    for scene in scenes:
        payload = _scene_review_payload(scene, project_id, db)
        for item in payload.get("character_sheet_references", []):
            if not isinstance(item, dict):
                continue
            path = item.get("path")
            if not path or str(path) not in image_paths:
                continue
            expected = item.get("expected_features")
            image_index = image_paths.index(str(path)) + 1
            name = str(item.get("name") or "character").strip()
            key = (image_index, name)
            if key in seen:
                continue
            seen.add(key)
            binding = {
                "image_index": image_index,
                "character_name": name,
                "view": str(item.get("view") or "front").strip(),
            }
            if isinstance(expected, dict):
                binding["expected_features"] = {
                    str(key): str(value) for key, value in expected.items() if str(value or "").strip()
                }
            bindings.append(binding)
    return bindings


def _multimodal_references_for_sequence(
    scenes: list[Scene],
    project_id: int,
    db,
    provider_name: str | None = None,
    model: str | None = None,
) -> dict[str, object]:
    """Bind the complete sequence asset pack to one provider request.

    A sequence-level request must not silently fall back to the first scene's
    references. The provider still receives bounded lists, but every atomic
    shot gets a chance to contribute its approved keyframe and dialogue audio.
    """
    supports_multimodal = (
        provider_name != "seedance_api"
        or _seedance_model_supports_multimodal_references(model)
    )
    shot_images: list[str] = []
    identity_images: list[str] = []
    audios: list[str] = []
    for scene in scenes:
        if scene.image_path and Path(scene.image_path).is_file() and scene.image_path not in shot_images:
            shot_images.append(str(scene.image_path))
        payload = _scene_review_payload(scene, project_id, db)
        for item in payload.get("character_sheet_references", []):
            path = item.get("path") if isinstance(item, dict) else None
            if path and Path(path).is_file() and path not in shot_images and path not in identity_images:
                identity_images.append(path)
        if supports_multimodal and scene.audio_path and Path(scene.audio_path).is_file():
            audios.append(str(scene.audio_path))

    if not supports_multimodal:
        shot_images = shot_images[:1]
        identity_images = []

    image_limit = _configured_reference_limit(provider_name, "MAX_REFERENCE_IMAGES", 9, model)
    # Character identity anchors are higher priority than additional shot
    # frames. Reserve their slots first, then distribute the remaining shot
    # frames across the sequence so a long request does not become an opening-
    # shot-only reference request.
    selected_identity = identity_images[:image_limit]
    selected_shots = _select_reference_paths(
        shot_images,
        max(0, image_limit - len(selected_identity)),
    )
    audio_limit = _configured_reference_limit(provider_name, "MAX_REFERENCE_AUDIOS", 3, model)
    scene_by_image = {
        str(scene.image_path): int(scene.scene_number)
        for scene in scenes
        if scene.image_path and str(scene.image_path) in selected_shots
    }
    identity_by_image = {}
    for scene in scenes:
        payload = _scene_review_payload(scene, project_id, db)
        for item in payload.get("character_sheet_references", []):
            if isinstance(item, dict) and item.get("path") in selected_identity:
                identity_by_image.setdefault(str(item["path"]), set()).add(str(item.get("name") or "character"))
    ordered_images = selected_shots + selected_identity
    selected_audios = _select_reference_paths(audios, audio_limit) if supports_multimodal else []
    scene_by_audio = {
        str(scene.audio_path): int(scene.scene_number)
        for scene in scenes
        if scene.audio_path and str(scene.audio_path) in selected_audios
    }
    audio_bindings = [
        {"audio_index": index, "scene_number": scene_by_audio[path]}
        for index, path in enumerate(selected_audios, start=1)
        if path in scene_by_audio
    ]
    image_bindings = []
    for index, path in enumerate(ordered_images, start=1):
        if path in scene_by_image:
            image_bindings.append({"image_index": index, "role": "shot_keyframe", "scene_number": scene_by_image[path]})
        else:
            image_bindings.append({
                "image_index": index,
                "role": "character_identity",
                "character_names": sorted(identity_by_image.get(path, {"character"})),
            })
    return {
        "images": ordered_images[:image_limit],
        "continuity_image": None,
        "videos": [],
        "audios": selected_audios,
        "sequence_image_bindings": image_bindings[:image_limit],
        "sequence_audio_bindings": audio_bindings,
    }


def _sequence_context_for_scene(scene: Scene, project_id: int, db, *, scenes: list[Scene] | None = None) -> dict:
    if scenes is None:
        scenes = db.query(Scene).filter(Scene.project_id == project_id).order_by(Scene.scene_number).all()
    context = build_sequence_context(
        scenes,
        scene.scene_number,
        sequence_id=f"project-{project_id}",
    ).as_dict()
    spatial_contracts = {}
    if SpatialControlAssetService().get_project_pack(project_id) is not None:
        for sequence_scene in scenes:
            contract = SpatialControlAssetService().get_scene_contract(
                project_id, sequence_scene.scene_number,
            )
            if isinstance(contract, dict):
                spatial_contracts[str(sequence_scene.scene_number)] = contract
    context["spatial_contracts"] = spatial_contracts
    return context


def _sequence_source_review_payload(scenes: list[Scene], timeline: list[dict], project_id: int) -> dict:
    """Describe intentional cuts without imposing the first actor or action on every frame."""
    ordered = sequence_shots(scenes)
    if not ordered or [shot.scene_number for shot in ordered] != [item.get("scene_number") for item in timeline]:
        raise ValueError("Sequence shots do not match the selected timeline")
    shots = [
        {
            **timing,
            **shot.staging(),
            "description": shot.visual_summary,
        }
        for shot, timing in zip(ordered, timeline)
    ]
    return {
        "scene_number": scenes[0].scene_number,
        "description": "A multi-shot sequence. Follow the timed shots. Changes of cast at planned cuts are expected.",
        "dialogue": "",
        "sequence_shots": shots,
        "visible_characters": [],
        "platform_aesthetic_contract": VisualStyleAssetService().platform_aesthetic_contract(project_id),
        "shot_plan": {"shot_role": "sequence", "multi_shot": True, "sequence_level": True,
                      "target_duration_seconds": timeline[-1]["end_seconds"]},
    }


def _scene_end_frame_path(project_id: int, scene_id: int) -> str:
    from src.utils.storage import storage_manager
    path = storage_manager.get_image_path(project_id, scene_id, f"scene_{scene_id}_end.png")
    return str(path)


def _scene_mid_frame_path(
    project_id: int,
    scene_id: int,
    anchor_index: int = 1,
    anchor_role: str = "performance_peak",
) -> str:
    from src.utils.storage import storage_manager
    safe_role = re.sub(r"[^a-z0-9_]+", "_", str(anchor_role).lower()).strip("_") or "anchor"
    path = storage_manager.get_image_path(
        project_id,
        scene_id,
        f"scene_{scene_id}_mid_{anchor_index:02d}_{safe_role}.png",
    )
    return str(path)


def _generate_end_frame(
    scene: Scene, project_id: int, shot_plan: VideoShotPlan, provider=None,
    scene_payload: dict | None = None,
    reference_image: str | None = None,
) -> str:
    provider = provider or get_generation_provider("local_comfyui")
    reference_image = reference_image or scene.image_path
    output_path = _scene_end_frame_path(project_id, scene.id)
    payload = {
        **(scene_payload or {}),
        "scene_number": scene.scene_number,
        "visual_description": shot_plan.end_frame_prompt,
        "dialogue": scene.dialogue,
        "stage": "end_frame",
    }
    references = payload.get("character_sheet_references") or []
    request = ImageGenerationRequest(
        prompt=shot_plan.end_frame_prompt,
        negative_prompt=shot_plan.negative_prompt,
        output_path=output_path,
        width=settings.GENERATION_WIDTH,
        height=settings.GENERATION_HEIGHT,
        steps=settings.GENERATION_STEPS,
        cfg_scale=settings.GENERATION_CFG,
        seed=stage_seed(scene.id, f"end_frame:{shot_plan.shot_role}"),
        reference_image=reference_image,
        use_ipadapter=bool(reference_image and settings.COMFYUI_REFERENCE_WORKFLOW_PATH),
        quality_mode=settings.GENERATION_QUALITY_PROFILE,
        character_references=references if len(references) > 1 else None,
    )
    from src.tasks.image_tasks import _generate_quality_candidates
    path, _quality = _generate_quality_candidates(provider, request, payload, reference_image)
    return path


def _generate_mid_frame(
    scene: Scene,
    project_id: int,
    shot_plan: VideoShotPlan,
    provider=None,
    scene_payload: dict | None = None,
    anchor: dict | None = None,
    anchor_index: int = 1,
    reference_image: str | None = None,
) -> str:
    provider = provider or get_generation_provider("local_comfyui")
    reference_image = reference_image or scene.image_path
    anchor = anchor if isinstance(anchor, dict) else {}
    anchor_role = str(anchor.get("role") or "performance_peak")
    output_path = _scene_mid_frame_path(project_id, scene.id, anchor_index, anchor_role)
    prompt = str(anchor.get("prompt") or shot_plan.mid_frame_prompt or shot_plan.director_prompt).strip()
    payload = {
        **(scene_payload or {}),
        "scene_number": scene.scene_number,
        "visual_description": prompt,
        "dialogue": scene.dialogue,
        "stage": "temporal_keyframe",
        "temporal_keyframe": {
            "index": anchor_index,
            "role": anchor_role,
            "position": anchor.get("position"),
            "strength": anchor.get("strength"),
            "source_reference": reference_image,
        },
    }
    references = payload.get("character_sheet_references") or []
    request = ImageGenerationRequest(
        prompt=prompt,
        negative_prompt=shot_plan.negative_prompt,
        output_path=output_path,
        width=settings.GENERATION_WIDTH,
        height=settings.GENERATION_HEIGHT,
        steps=settings.GENERATION_STEPS,
        cfg_scale=settings.GENERATION_CFG,
        seed=stage_seed(scene.id, f"mid_frame:{anchor_index}:{anchor_role}:{shot_plan.shot_role}"),
        reference_image=reference_image,
        use_ipadapter=bool(reference_image and settings.COMFYUI_REFERENCE_WORKFLOW_PATH),
        quality_mode=settings.GENERATION_QUALITY_PROFILE,
        character_references=references if len(references) > 1 else None,
    )
    from src.tasks.image_tasks import _generate_quality_candidates
    path, _quality = _generate_quality_candidates(provider, request, payload, reference_image)
    return path


def _reference_for_scene(scene: Scene, project_id: int, db) -> str | None:
    from src.tasks.image_tasks import _get_reference_image, _turnaround_view_for_scene, _visual_character
    character = _visual_character(scene, project_id, db)
    if not character:
        return None
    view = _turnaround_view_for_scene(scene)
    if view not in {"front", "back", "full_body"}:
        matched = _get_reference_image(character, project_id, scene)
        if matched:
            return matched
    return _get_reference_image(character, project_id) or scene.image_path


def _sequence_segment_quality_report(
    scene: Scene,
    segment_path: str,
    project_id: int,
    db,
    provider_metadata: dict,
    expected_duration_seconds: float | None = None,
) -> dict:
    """Review each atomic clip published from a sequence-level generation.

    Sequence generation has one provider request, but composition consumes
    atomic scene files. Each published file therefore needs its own technical
    metrics and final VLM review; otherwise a bad cut can inherit the
    sequence-level pass for the first scene.
    """
    segment_metadata = _derive_sequence_segment_provider_metadata(
        provider_metadata,
        expected_duration_seconds=expected_duration_seconds,
        scene_number=getattr(scene, "scene_number", None),
    )
    if segment_metadata.get("video_sha256"):
        segment_metadata["sequence_source_video_sha256"] = segment_metadata["video_sha256"]
    segment_metadata["video_sha256"] = file_hash(Path(segment_path))
    base_report = {
        "kind": "video_candidate_selection",
        "status": "passed",
        "selected_provider_metadata": segment_metadata,
    }
    if settings.GENERATION_REQUIRE_VIDEO_REVIEW or settings.FACE_IDENTITY_AUDIT_ENABLED:
        # A sequence may cut to a listener or an entirely different cast.
        # Resolve identity, framing and performance requirements for this cut.
        scene_payload = _scene_review_payload(scene, project_id, db)
        reference = _reference_for_scene(scene, project_id, db)
        plan = VideoDirectorService(planning_only=True).plan_scene(
            scene, project_id, scene_payload["visible_characters"],
            story_contract=scene_payload.get("story_contract"),
        )
        if expected_duration_seconds is not None:
            plan = replace(plan, target_duration_seconds=expected_duration_seconds,
                           num_frames=max(1, ceil(expected_duration_seconds * plan.fps)))
        if settings.GENERATION_REQUIRE_VIDEO_REVIEW:
            return _review_final_video_after_postprocess(
                segment_path, scene, project_id, db, quality_report=base_report,
                reference=reference, shot_plan=plan, review_payload=scene_payload,
            )

    metrics = video_candidate_metrics(segment_path)
    metrics["start_frame_reference"] = video_start_frame_reference_metrics(
        segment_path,
        scene.image_path,
    )
    end_frame_reference = _scene_end_frame_path(project_id, scene.id)
    if Path(end_frame_reference).is_file():
        metrics["end_frame_reference"] = video_end_frame_reference_metrics(
            segment_path, end_frame_reference,
        )
    _apply_audio_quality_contract(metrics, segment_metadata)
    if settings.FACE_IDENTITY_AUDIT_ENABLED:
        _attach_face_identity_evidence(metrics, segment_path, reference, scene_payload, plan.as_dict())
    error = None
    if metrics.get("status") != "available":
        error = "sequence segment technical metrics are unavailable"
    elif temporal_sample_evidence_error(metrics, context="sequence segment"):
        error = temporal_sample_evidence_error(metrics, context="sequence segment")
    elif (
        isinstance(metrics.get("max_black_run_seconds"), (int, float))
        and metrics["max_black_run_seconds"] > settings.GENERATION_VIDEO_MAX_BLACK_SECONDS
    ):
        error = "sequence segment contains an excessive black-frame run"
    elif (
        isinstance(metrics.get("black_frame_ratio"), (int, float))
        and metrics["black_frame_ratio"] > settings.GENERATION_VIDEO_MAX_BLACK_FRAME_RATIO
    ):
        error = "sequence segment contains too many black frames"
    elif (
        metrics.get("audio_expected") is True
        and metrics.get("audio_quality_status") != "passed"
    ):
        error = "sequence segment native-audio contract did not pass"
    elif (
        isinstance(metrics.get("start_frame_reference"), dict)
        and metrics["start_frame_reference"].get("status") == "available"
        and metrics["start_frame_reference"].get("score", 5.0)
        < settings.GENERATION_VIDEO_START_FRAME_REFERENCE_MIN_SCORE
    ):
        error = "sequence segment opening frame reference did not pass"
    elif (
        isinstance(metrics.get("end_frame_reference"), dict)
        and metrics["end_frame_reference"].get("status") == "available"
        and metrics["end_frame_reference"].get("score", 5.0)
        < settings.GENERATION_VIDEO_END_FRAME_REFERENCE_MIN_SCORE
    ):
        error = "sequence segment ending frame reference did not pass"
    error = _required_video_evidence_error({"technical_metrics": metrics}, final=True) or error
    report = {
        **base_report,
        "status": "needs_review" if error else "passed",
        "video_sha256": segment_metadata["video_sha256"],
        "technical_metrics": metrics,
        "error": error,
    }
    write_report(Path(segment_path).with_suffix(".quality.json"), report)
    return report


def _validate_sequence_boundary_report(boundary_report: dict, report_path: Path) -> None:
    """Require measurable continuity evidence before publishing sequence cuts."""
    if boundary_report.get("status") != "available":
        raise ReviewError(
            "Sequence boundary quality gate is unavailable; refusing to publish without "
            f"continuity evidence: report={report_path}"
        )
    severe_count = int(boundary_report.get("severe_transition_count") or 0)
    geometry_count = int(boundary_report.get("geometry_mismatch_count") or 0)
    fps_count = int(boundary_report.get("fps_mismatch_count") or 0)
    pixel_format_count = int(boundary_report.get("pixel_format_mismatch_count") or 0)
    audio_format_count = int(boundary_report.get("audio_format_mismatch_count") or 0)
    if severe_count or geometry_count or fps_count or pixel_format_count or audio_format_count:
        raise ReviewError(
            "Sequence boundary quality gate failed: "
            f"severe_transitions={severe_count}, geometry_mismatches={geometry_count}, "
            f"fps_mismatches={fps_count}, pixel_format_mismatches={pixel_format_count}, "
            f"audio_format_mismatches={audio_format_count}; "
            f"report={report_path}"
        )


def _derive_sequence_segment_provider_metadata(
    provider_metadata: dict | None,
    *,
    expected_duration_seconds: float | None,
    scene_number: int | None = None,
) -> dict:
    """Adapt aggregate provider evidence to one atomically published segment."""
    metadata = dict(provider_metadata or {})
    contract = metadata.get("request_contract")
    if not isinstance(contract, dict):
        return metadata
    derived_contract = dict(contract)
    if expected_duration_seconds is not None:
        derived_contract["duration_seconds"] = round(float(expected_duration_seconds), 3)
    if scene_number is not None:
        derived_contract["sequence_segment_scene_number"] = int(scene_number)
        sequence_shot_contracts = contract.get("sequence_shot_contracts")
        scene_contract_hash = next(
            (
                item.get("scene_contract_hash")
                for item in (sequence_shot_contracts or [])
                if isinstance(item, dict)
                and item.get("scene_number") == int(scene_number)
                and item.get("scene_contract_hash")
            ),
            None,
        )
        if scene_contract_hash:
            spatial_asset_pack = dict(
                derived_contract.get("spatial_asset_pack")
                if isinstance(derived_contract.get("spatial_asset_pack"), dict)
                else {}
            )
            spatial_asset_pack["scene_contract_hash"] = scene_contract_hash
            derived_contract["spatial_asset_pack"] = spatial_asset_pack
    derived_contract["derived_from_sequence"] = True
    derived_contract.pop("contract_hash", None)
    encoded = json.dumps(
        derived_contract,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    derived_contract["contract_hash"] = hashlib.sha256(encoded).hexdigest()
    metadata["request_contract"] = derived_contract
    metadata["request_contract_hash"] = derived_contract["contract_hash"]
    metadata["derived_from_sequence"] = True
    return metadata


_VIDEO_SIDECARS = (".quality.json", ".final_review.json", ".provider.json", ".continuity.json", ".last_frame.png")


def _published_paths(payload, staging, output):
    # Keep the original candidate paths and sampled frame paths as audit evidence.
    replacements = {str(staging): str(output)}
    replacements.update({str(staging.with_suffix(k)): str(output.with_suffix(k)) for k in _VIDEO_SIDECARS})

    def rewrite(value):
        if isinstance(value, dict):
            return {key: rewrite(item) for key, item in value.items()}
        if isinstance(value, list):
            return [rewrite(item) for item in value]
        return replacements.get(value, value) if isinstance(value, str) else value

    return rewrite(payload)


def _promote_sequence_sidecar(staging_path: Path, output_path: Path, suffix: str) -> None:
    source = staging_path.with_suffix(suffix)
    if source.is_file():
        if suffix.endswith(".json"):
            payload = json.loads(source.read_text(encoding="utf-8"))
            _write_json_sidecar(source, _published_paths(payload, staging_path, output_path))
        source.replace(output_path.with_suffix(suffix))


def _publish_sequence_artifacts_atomically(
    staging_paths: list[Path],
    output_paths: list[Path],
    *,
    finalize: Callable[[], None] | None = None,
) -> None:
    """Keep old media recoverable until the caller has committed the new paths."""
    if not staging_paths or len(staging_paths) != len(output_paths):
        raise ValueError("Sequence staging and output batches must have equal nonzero sizes")
    # All extensions of the same shot share one set of reports. Acquire locks
    # in path order so an overlapping retake cannot interleave with rollback.
    targets = {path.resolve().with_suffix(".quality.json") for path in output_paths}
    sources = {path.resolve().with_suffix(".quality.json") for path in staging_paths}
    if len(targets) != len(output_paths) or len(sources) != len(staging_paths) or sources & targets:
        raise ValueError("Staged and published shots must have distinct artifact paths")
    with ExitStack() as locks:
        for target in sorted(targets):
            locks.enter_context(json_update_lock(target))
        _replace_video_artifacts(staging_paths, output_paths, finalize)


def _replace_video_artifacts(
    staging_paths: list[Path], output_paths: list[Path], finalize: Callable[[], None] | None,
) -> None:
    pairs: list[tuple[Path | None, Path]] = []
    for staging_path, output_path in zip(staging_paths, output_paths):
        if not staging_path.is_file():
            raise FileNotFoundError(f"Missing staged sequence clip: {staging_path}")
        pairs.append((staging_path, output_path))
        for suffix in _VIDEO_SIDECARS:
            source = staging_path.with_suffix(suffix)
            destination = output_path.with_suffix(suffix)
            if not source.is_file():
                # A previous take's last frame or metadata must not survive a replacement.
                if destination.is_file():
                    pairs.append((None, destination))
                continue
            if suffix.endswith(".json"):
                try:
                    payload = json.loads(source.read_text(encoding="utf-8"))
                    if not isinstance(payload, dict):
                        raise ValueError("Expected a JSON object")
                    _write_json_sidecar(source, _published_paths(payload, staging_path, output_path))
                except (OSError, TypeError, ValueError) as exc:
                    raise ValueError(f"Invalid staged sequence sidecar: {source}") from exc
            pairs.append((source, destination))

    publish_artifacts(pairs, finalize=finalize, description="complete sequence batch")


def _review_score_from_batch(batch: dict, key: str) -> float | None:
    value = (batch.get("review") or {}).get(key)
    if isinstance(value, dict) and isinstance(value.get("score"), (int, float)):
        return float(value["score"])
    return None


def _story_mismatch_message(review: dict) -> str | None:
    """Keep the reason for a failed action check in candidate and publication reports."""
    if review.get("status") != "needs_review":
        return None
    transition = review.get("action_transition") or {}
    evidence = None
    if transition.get("status") == "needs_review":
        evidence = (transition.get("story_match") or {}).get("evidence")
    if not evidence:
        evidence = next((b["story_mismatch"] for b in review.get("batches") or []
                         if isinstance(b, dict) and b.get("story_mismatch")), None)
    if not evidence:
        return None
    scene = review.get("scene") or {}
    number = scene.get("scene_number")
    action = (scene.get("story_contract") or {}).get("single_action")
    prefix = f"第 {number} 镜" if number else "分镜"
    target = f"「{action[:90]}」" if isinstance(action, str) and action else ""
    return f"{prefix}{target}与画面不符，需复核。{str(evidence).strip()[:300]}"


def _video_gate_scores(review_report: dict) -> dict[str, float]:
    batches = review_report.get("batches") or []
    scores: dict[str, list[float]] = {
        "facial_identity": [],
        "identity_consistency": [],
        "temporal_consistency": [],
    }
    for batch in batches:
        for key in scores:
            score = _review_score_from_batch(batch, key)
            if score is not None:
                scores[key].append(score)
    return {key: min(values) for key, values in scores.items() if values}


def _video_gate_evidence_complete(review_report: dict) -> bool:
    """Require identity and temporal evidence in every VLM review batch."""
    batches = review_report.get("batches") or []
    if not batches:
        return False
    required = {"facial_identity", "identity_consistency", "temporal_consistency"}
    for batch in batches:
        review = batch.get("review") if isinstance(batch, dict) else None
        if not isinstance(review, dict) or not required.issubset(review):
            return False
        for key in required:
            value = review.get(key)
            if (
                not isinstance(value, dict)
                or isinstance(value.get("score"), bool)
                or not isinstance(value.get("score"), (int, float))
                or not isfinite(float(value["score"]))
                or not 0 <= float(value["score"]) <= 5
                or not isinstance(value.get("evidence"), str)
                or len(value["evidence"].strip()) < 12
            ):
                return False
    return True


def _video_platform_score(review_report: dict) -> float | None:
    scores = []
    for batch in review_report.get("batches") or []:
        attach_video_aesthetic_gate(batch)
        attach_platform_reference_gate(batch)
        if isinstance(batch.get("platform_score"), (int, float)):
            scores.append(float(batch["platform_score"]))
            continue
        review = batch.get("review") if isinstance(batch.get("review"), dict) else {}
        score = platform_video_score(review)
        if score is not None:
            scores.append(score)
    if not scores:
        return None
    return round(min(scores), 2)


def _video_aesthetic_gate_summary(review_report: dict) -> dict | None:
    gates = [
        batch.get("video_aesthetic_gate")
        for batch in review_report.get("batches") or []
        if isinstance(batch.get("video_aesthetic_gate"), dict)
    ]
    if not gates:
        return None
    failed = [gate for gate in gates if gate.get("status") != "passed"]
    selected = failed[0] if failed else min(gates, key=lambda item: item.get("average", 5))
    return {
        "status": "needs_review" if failed else "passed",
        "min_score": selected.get("min_score"),
        "average": selected.get("average"),
        "low": selected.get("low", {}),
        "missing": selected.get("missing", []),
    }


def _platform_reference_gate_summary(review_report: dict) -> dict | None:
    for batch in review_report.get("batches") or []:
        if isinstance(batch, dict) and "platform_reference_gate" not in batch:
            attach_platform_reference_gate(batch)
    gates = [
        batch.get("platform_reference_gate")
        for batch in review_report.get("batches") or []
        if isinstance(batch.get("platform_reference_gate"), dict)
    ]
    if not gates:
        return None
    failed = [gate for gate in gates if gate.get("status") != "passed"]
    selected = failed[0] if failed else min(gates, key=lambda item: item.get("average", 5))
    return {
        "status": "needs_review" if failed else "passed",
        "min_score": selected.get("min_score"),
        "average": selected.get("average"),
        "low": selected.get("low", {}),
        "missing": selected.get("missing", []),
    }


def _video_character_distinctiveness_gate_summary(review_report: dict, scene: dict | None = None) -> dict | None:
    scene = scene or review_report.get("scene") or {}
    for batch in review_report.get("batches") or []:
        if isinstance(batch, dict) and "character_distinctiveness_gate" not in batch:
            attach_video_character_distinctiveness_gate(batch, scene)
    gates = [
        batch.get("character_distinctiveness_gate")
        for batch in review_report.get("batches") or []
        if isinstance(batch.get("character_distinctiveness_gate"), dict)
    ]
    if not gates:
        return None
    failed = [gate for gate in gates if gate.get("status") != "passed"]
    selected = failed[0] if failed else min(gates, key=lambda item: item.get("average", 5))
    return {
        "status": "needs_review" if failed else "passed",
        "min_score": selected.get("min_score"),
        "average": selected.get("average"),
        "low": selected.get("low", {}),
        "missing": selected.get("missing", []),
    }


def _video_performance_gate_summary(review_report: dict, scene: dict | None = None) -> dict | None:
    scene = scene or review_report.get("scene") or {}
    for batch in review_report.get("batches") or []:
        if isinstance(batch, dict) and "video_performance_gate" not in batch:
            attach_video_performance_gate(batch, scene)
    gates = [
        batch.get("video_performance_gate")
        for batch in review_report.get("batches") or []
        if isinstance(batch.get("video_performance_gate"), dict)
    ]
    if not gates:
        return None
    failed = [gate for gate in gates if gate.get("status") != "passed"]
    selected = failed[0] if failed else min(gates, key=lambda item: item.get("average", 5))
    return {
        "status": "needs_review" if failed else "passed",
        "min_score": selected.get("min_score"),
        "average": selected.get("average"),
        "low": selected.get("low", {}),
        "missing": selected.get("missing", []),
    }


def _video_aesthetic_gate_passes(candidate: dict) -> bool:
    gate = candidate.get("video_aesthetic_gate")
    if not isinstance(gate, dict):
        return not settings.GENERATION_REQUIRE_VIDEO_REVIEW
    return _video_summary_gate_passes(gate)


def _platform_reference_gate_passes(candidate: dict) -> bool:
    gate = candidate.get("platform_reference_gate")
    if not isinstance(gate, dict):
        return not settings.GENERATION_REQUIRE_VIDEO_REVIEW
    return _video_summary_gate_passes(gate)


def _video_character_distinctiveness_gate_passes(candidate: dict) -> bool:
    gate = candidate.get("character_distinctiveness_gate")
    if not isinstance(gate, dict):
        return True
    return _video_summary_gate_passes(gate)


def _video_performance_gate_passes(candidate: dict) -> bool:
    gate = candidate.get("video_performance_gate")
    if not isinstance(gate, dict):
        shot_plan = candidate.get("shot_plan")
        if isinstance(shot_plan, dict):
            role = str(shot_plan.get("shot_role") or "").strip().lower()
            dialogue = str(shot_plan.get("dialogue") or candidate.get("dialogue") or "").strip()
            if role and (role != "establishing" or dialogue.lower() not in NO_DIALOGUE_MARKERS):
                return not settings.GENERATION_REQUIRE_VIDEO_REVIEW
        return True
    return _video_summary_gate_passes(gate)


def _video_summary_gate_passes(gate: dict) -> bool:
    """Validate compact gate summaries before allowing candidate promotion."""
    return gate_passed(gate, require_average=True)


def _video_gate_passes(candidate: dict) -> tuple[bool, dict[str, float]]:
    scores = candidate.get("gate_scores") or {}
    if not scores:
        return (not settings.GENERATION_REQUIRE_VIDEO_REVIEW), {}
    if settings.GENERATION_REQUIRE_VIDEO_REVIEW:
        if candidate.get("gate_evidence_complete") is False:
            return False, scores
        required = {"facial_identity", "identity_consistency", "temporal_consistency"}
        if not required.issubset(scores):
            return False, scores
    for key, value in scores.items():
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not isfinite(float(value))
            or not 0 <= float(value) <= 5
        ):
            return False, scores
    identity_min = settings.GENERATION_VIDEO_IDENTITY_MIN_SCORE
    temporal_min = settings.GENERATION_VIDEO_TEMPORAL_MIN_SCORE
    identity_ok = all(
        scores.get(key, identity_min) >= identity_min
        for key in ("facial_identity", "identity_consistency")
    )
    temporal_ok = scores.get("temporal_consistency", temporal_min) >= temporal_min
    return identity_ok and temporal_ok, scores


def _track_contract(metadata) -> dict:
    contract = metadata.get("request_contract") if isinstance(metadata, dict) else None
    return contract if isinstance(contract, dict) else {}


def _motion_track_error(review: dict, *, final=False) -> str | None:
    contract = _track_contract(review.get("provider_metadata"))
    union_mode = ltx_union.mode(review.get("shot_plan"))
    route = contract.get("local_engine_route") or {}
    if union_mode or "union_control" in contract or (
        isinstance(route, dict) and route.get("model_profile") in ltx_union.PROFILES.values()
    ):
        try:
            digest = file_hash(Path(review["path"]))
        except (OSError, KeyError, TypeError, ValueError):
            return "无法验证 Union Control 视频文件"
        if (union_mode and route.get("model_profile") != ltx_union.PROFILES.get(union_mode)) or not (
            union_reference.matches(review.get("technical_metrics") or {}, contract, digest, final=final)
        ):
            motion = (review.get("technical_metrics") or {}).get("driving_motion_reference") or {}
            if isinstance(motion, dict) and motion.get("error"):
                return f"Union Control 动作检查失败 {motion['error']}"
            if union_mode == "pose" and isinstance(motion, dict) and not pose_review.matches(motion.get("pose")):
                return "Union Control 人物关节动作与参考视频不匹配，请检查遮挡、动作幅度和左右方向"
            return "Union Control 缺少匹配的驱动视频，或成片动作时序和方向未通过校验"
        return None
    signature = contract.get("motion_tracks")
    metrics = review.get("technical_metrics") or {}
    evidence = metrics.get("motion_track_adherence") if isinstance(metrics, dict) else None
    if not (signature or evidence or motion_tracks.plan_tracks(review.get("shot_plan"))):
        return None
    try:
        digest = file_hash(Path(review["path"]))
    except (OSError, KeyError, TypeError, ValueError):
        return "无法验证轨迹视频文件"
    if not motion_track_review.matches(evidence, signature, digest):
        return (evidence.get("error") if isinstance(evidence, dict) else None) or "视频缺少与本次请求匹配的运动轨迹证据"
    return None


def _attach_video_technical_metrics(candidate: dict) -> None:
    if not candidate.get("path"):
        return
    metrics = (
        candidate.get("technical_metrics")
        if isinstance(candidate.get("technical_metrics"), dict)
        else video_candidate_metrics(candidate["path"])
    )
    request = candidate.get("request") if isinstance(candidate.get("request"), dict) else {}
    reference_image = request.get("image_path") or request.get("reference_image")
    if reference_image and "start_frame_reference" not in metrics:
        metrics["start_frame_reference"] = video_start_frame_reference_metrics(
            candidate["path"], reference_image,
        )
    end_frame_reference = request.get("end_image") or request.get("end_frame")
    if end_frame_reference and "end_frame_reference" not in metrics:
        metrics["end_frame_reference"] = video_end_frame_reference_metrics(
            candidate["path"], end_frame_reference,
        )
    keyframes = request.get("keyframe_images")
    if isinstance(keyframes, list) and "keyframe_references" not in metrics:
        metrics["keyframe_references"] = _keyframe_reference_metrics(
            candidate["path"],
            keyframes,
            source_fps=request.get("fps"),
            target_fps=metrics.get("fps"),
        )
    continuity_reference = request.get("continuity_reference_image")
    if continuity_reference and "continuity_reference" not in metrics:
        metrics["continuity_reference"] = video_continuity_reference_metrics(
            candidate["path"], continuity_reference,
        )
    tracks = motion_tracks.plan_tracks(candidate.get("shot_plan"))
    if tracks and "motion_track_adherence" not in metrics:
        metrics["motion_track_adherence"] = motion_track_review.review_video(
            candidate["path"], tracks, _track_contract(candidate.get("provider_metadata")),
        )
    contract = _track_contract(candidate.get("provider_metadata"))
    if "union_control" in contract:
        metrics["driving_motion_reference"] = union_reference.motion_review(candidate["path"], metrics, contract)
    elif _driving_motion_expected(candidate) and "driving_motion_reference" not in metrics:
        references = request.get("reference_videos")
        driving_video = references[0] if isinstance(references, list) and references else None
        if driving_video and Path(str(driving_video)).is_file():
            metrics["driving_motion_reference"] = video_motion_reference_metrics(
                metrics,
                video_candidate_metrics(str(driving_video)),
            )
        else:
            metrics["driving_motion_reference"] = {
                "status": "unavailable", "score": None,
                "error": "explicit driving video is missing",
            }
    if _is_long_form_shot_plan(candidate.get("shot_plan")) and metrics.get("status") == "available":
        metrics["technical_score"] = video_technical_score(
            metrics,
            duration_low=4.0,
            duration_high=30.0,
            duration_soft_low=2.0,
            duration_soft_high=32.0,
        )
    _apply_audio_quality_contract(metrics, candidate.get("provider_metadata"))
    candidate["technical_metrics"] = metrics
    if isinstance(metrics.get("technical_score"), (int, float)):
        candidate["technical_score"] = float(metrics["technical_score"])


def _keyframe_reference_metrics(
    video_path: str,
    keyframes: list[dict],
    *,
    source_fps: float | int | None = None,
    target_fps: float | int | None = None,
) -> list[dict]:
    """Score temporal anchors, preserving their timestamp across FPS conversion."""
    results = []
    for item in keyframes:
        if not isinstance(item, dict):
            continue
        source_index = item.get("frame_index")
        evaluated_index = source_index
        if (
            isinstance(source_index, int)
            and not isinstance(source_index, bool)
            and isinstance(source_fps, (int, float))
            and isinstance(target_fps, (int, float))
            and float(source_fps) > 0
            and float(target_fps) > 0
        ):
            evaluated_index = max(0, round(source_index * float(target_fps) / float(source_fps)))
        reference_path = item.get("path") or item.get("locator")
        metrics = video_frame_reference_metrics(
            video_path,
            reference_path,
            evaluated_index,
        )
        metrics.update({
            "source_frame_index": source_index,
            "frame_index": evaluated_index,
            "role": item.get("role") or item.get("keyframe_role"),
            "strength": item.get("strength"),
        })
        results.append(metrics)
    return results


def _apply_audio_quality_contract(metrics: dict, provider_metadata: dict | None) -> dict:
    """Score presence and duration alignment when the provider requested audio."""
    audio_expected = bool(
        isinstance(provider_metadata, dict)
        and (
            provider_metadata.get("requested_generate_audio") is True
            or provider_metadata.get("requested_reference_audio") is True
        )
    )
    if not audio_expected:
        return metrics
    metrics["audio_expected"] = True
    if metrics.get("audio_present") is not True:
        metrics["audio_quality_status"] = "missing"
        metrics["audio_sync_score"] = 0.0
    elif (
        isinstance(metrics.get("audio_duration_delta_seconds"), bool)
        or not isinstance(metrics.get("audio_duration_delta_seconds"), (int, float))
        or not isfinite(float(metrics["audio_duration_delta_seconds"]))
        or float(metrics["audio_duration_delta_seconds"]) < 0
    ):
        # A present stream with no measurable duration cannot prove sync.
        # Do not turn an ffprobe blind spot into a false production pass.
        metrics["audio_quality_status"] = "unavailable"
        metrics["audio_sync_score"] = 0.0
    else:
        delta = float(metrics["audio_duration_delta_seconds"])
        tolerance = settings.GENERATION_VIDEO_AUDIO_SYNC_TOLERANCE_SECONDS
        metrics["audio_quality_status"] = "passed" if delta <= tolerance else "needs_review"
        metrics["audio_sync_score"] = round(max(0.0, 5.0 - min(delta / tolerance, 5.0)), 2)
    start_delta = metrics.get("audio_video_start_delta_seconds")
    if start_delta is not None and (
        isinstance(start_delta, bool)
        or not isinstance(start_delta, (int, float))
        or not isfinite(float(start_delta))
        or float(start_delta) < 0
    ):
        metrics["audio_quality_status"] = "unavailable"
        metrics["audio_sync_score"] = 0.0
        metrics["audio_sync_error"] = "audio/video stream start offset evidence is invalid"
    elif isinstance(start_delta, (int, float)):
        start_delta = abs(float(start_delta))
        metrics["audio_video_start_delta_seconds"] = round(start_delta, 3)
        tolerance = settings.GENERATION_VIDEO_AUDIO_SYNC_TOLERANCE_SECONDS
        if start_delta > tolerance:
            metrics["audio_quality_status"] = "needs_review"
            metrics["audio_sync_score"] = 0.0
            metrics["audio_sync_error"] = (
                "audio/video stream start offset exceeds "
                f"{tolerance:.3f}s: {start_delta:.3f}s"
            )
        elif isinstance(metrics.get("audio_sync_score"), (int, float)):
            metrics["audio_sync_score"] = round(min(
                float(metrics["audio_sync_score"]),
                max(0.0, 5.0 - start_delta / tolerance * 5.0),
            ), 2)
    if metrics.get("audio_present") is True:
        signal_status = metrics.get("audio_signal_status")
        if signal_status == "near_silent":
            metrics["audio_quality_status"] = "needs_review"
            metrics["audio_signal_error"] = (
                "audio stream is present but contains near-silence; generated dialogue/audio cannot be trusted"
            )
            metrics["audio_sync_score"] = 0.0
        elif signal_status != "usable":
            metrics["audio_quality_status"] = "unavailable"
            metrics["audio_sync_score"] = 0.0
        if metrics.get("audio_clipping_status") == "clipped":
            metrics["audio_quality_status"] = "needs_review"
            metrics["audio_signal_error"] = "audio signal reaches digital full scale and may be clipped"
            metrics["audio_sync_score"] = 0.0
    if (
        isinstance(metrics.get("technical_score"), bool)
        or not isinstance(metrics.get("technical_score"), (int, float))
        or not isfinite(float(metrics["technical_score"]))
    ):
        metrics["technical_score"] = 0.0
    else:
        metrics["technical_score"] = round(min(
            float(metrics["technical_score"]),
            float(metrics["audio_sync_score"]),
        ), 2)
    return metrics


def _is_long_form_shot_plan(shot_plan) -> bool:
    return isinstance(shot_plan, dict) and shot_plan.get("multi_shot") is True


def _quality_report_has_long_form(quality_report: dict) -> bool:
    candidates = quality_report.get("candidates") if isinstance(quality_report, dict) else None
    return any(
        _is_long_form_shot_plan(candidate.get("shot_plan"))
        for candidate in (candidates or [])
        if isinstance(candidate, dict)
    )


def _candidate_gate_average(candidate: dict, key: str) -> float | None:
    gate = candidate.get(key)
    if isinstance(gate, dict) and isinstance(gate.get("average"), (int, float)):
        return float(gate["average"])
    return None


def _video_critical_floor_score(candidate: dict) -> float | None:
    scores: list[float] = []
    gate_scores = candidate.get("gate_scores") if isinstance(candidate.get("gate_scores"), dict) else {}
    for key in ("facial_identity", "identity_consistency", "temporal_consistency"):
        value = gate_scores.get(key)
        if isinstance(value, (int, float)):
            scores.append(float(value))
    for key in ("video_aesthetic_gate", "platform_reference_gate", "character_distinctiveness_gate", "video_performance_gate"):
        value = _candidate_gate_average(candidate, key)
        if value is not None:
            scores.append(value)
    platform_score = candidate.get("platform_score")
    if isinstance(platform_score, (int, float)):
        scores.append(float(platform_score))
    if not scores:
        return None
    return min(scores)


def _video_selection_score(candidate: dict) -> float:
    return round(max(0.0, min(5.0, sum(_video_selection_components(candidate).values()))), 2)


def _video_selection_components(candidate: dict) -> dict[str, float]:
    """Return the explainable weighted components used to rank candidates."""
    platform_score = candidate.get("platform_score")
    average = candidate.get("average")
    technical_score = candidate.get("technical_score")
    distinctiveness_score = candidate.get("character_distinctiveness_score")
    performance_score = candidate.get("video_performance_score")
    aesthetic_score = _candidate_gate_average(candidate, "video_aesthetic_gate")
    reference_score = _candidate_gate_average(candidate, "platform_reference_gate")
    critical_floor_score = _video_critical_floor_score(candidate)
    if not isinstance(platform_score, (int, float)):
        platform_score = average if isinstance(average, (int, float)) else 0.0
    if not isinstance(average, (int, float)):
        average = platform_score
    if not isinstance(technical_score, (int, float)):
        technical_score = platform_score
    if not isinstance(distinctiveness_score, (int, float)):
        distinctiveness_score = platform_score
    if not isinstance(performance_score, (int, float)):
        performance_score = platform_score
    if not isinstance(aesthetic_score, (int, float)):
        aesthetic_score = platform_score
    if not isinstance(reference_score, (int, float)):
        reference_score = platform_score
    if not isinstance(critical_floor_score, (int, float)):
        critical_floor_score = min(
            float(value)
            for value in (platform_score, average, technical_score, distinctiveness_score, performance_score)
            if isinstance(value, (int, float))
        )
    return {
        "platform": float(platform_score) * 0.16,
        "review_average": float(average) * 0.10,
        "technical": float(technical_score) * 0.07,
        "character_distinctiveness": float(distinctiveness_score) * 0.14,
        "performance": float(performance_score) * 0.14,
        "aesthetic": float(aesthetic_score) * 0.04,
        "platform_reference": float(reference_score) * 0.15,
        "critical_floor": float(critical_floor_score) * 0.20,
    }


def _validate_video_decision(review: dict) -> None:
    """Exclude malformed reviewer results before scoring, retry or delivery."""
    if is_valid_review_score(review.get("average")):
        return
    if review.get("status") in ("passed", "needs_review"):
        review.update(status="error", error="Video review returned an invalid average score")
    review["average"] = 0


def _review_final_video_after_postprocess(
    video_path: str,
    scene: Scene,
    project_id: int | None,
    db,
    *,
    quality_report: dict,
    reference: str | None = None,
    shot_plan: VideoShotPlan | None = None,
    review_payload: dict | None = None,
) -> dict:
    """Review the final normalized clip before accepting it for composition."""
    reviewer = GenerationReviewService()
    scene_payload = review_payload if review_payload is not None else _scene_review_payload(scene, project_id, db)
    shot_plan_payload = scene_payload.get("shot_plan") or (shot_plan.as_dict() if shot_plan else None)
    review_scene_payload = {**scene_payload, "shot_plan": shot_plan_payload}
    review_path = Path(video_path).with_suffix(".final_review.json")
    input_digest = file_hash(Path(video_path))
    technical_metrics = video_candidate_metrics(video_path)
    technical_metrics["start_frame_reference"] = video_start_frame_reference_metrics(
        video_path, scene.image_path,
    )
    _attach_face_identity_evidence(technical_metrics, video_path, reference, scene_payload, shot_plan_payload)
    provider_metadata = quality_report.get("selected_provider_metadata")
    tracks = motion_tracks.plan_tracks(shot_plan_payload)
    if tracks:
        technical_metrics["motion_track_adherence"] = motion_track_review.review_video(
            video_path, tracks, _track_contract(provider_metadata),
        )
    contract = _track_contract(provider_metadata)
    union_mode = ltx_union.mode(shot_plan_payload)
    if union_mode or "union_control" in contract:
        technical_metrics["driving_motion_reference"] = union_reference.motion_review(
            video_path, technical_metrics, contract, final=True,
        )
    first_frame_only = bool(tracks or union_mode or scene_payload.get("sequence_shots")) or (
        isinstance(provider_metadata, dict) and provider_metadata.get("provider_name") == "local_omni"
    )
    end_frame_reference = None if first_frame_only else _scene_end_frame_path(project_id, scene.id)
    if end_frame_reference and Path(end_frame_reference).is_file():
        technical_metrics["end_frame_reference"] = video_end_frame_reference_metrics(
            video_path, end_frame_reference,
        )
    request_contract = provider_metadata.get("request_contract") if isinstance(provider_metadata, dict) else None
    keyframes = request_contract.get("keyframes") if isinstance(request_contract, dict) else None
    if isinstance(keyframes, list):
        technical_metrics["keyframe_references"] = _keyframe_reference_metrics(
            video_path,
            keyframes,
            source_fps=request_contract.get("fps"),
            target_fps=technical_metrics.get("fps"),
        )
    _apply_audio_quality_contract(
        technical_metrics,
        quality_report.get("selected_provider_metadata"),
    )
    request_contract_audit = audit_video_output_contract(
        request_contract,
        provider_metadata,
        technical_metrics,
        video_path,
        allow_postprocess_container_conversion=True,
    )
    if _quality_report_has_long_form(quality_report) and technical_metrics.get("status") == "available":
        technical_metrics["technical_score"] = video_technical_score(
            technical_metrics,
            duration_low=4.0,
            duration_high=30.0,
            duration_soft_low=2.0,
            duration_soft_high=32.0,
        )
    review = reviewer.review_video(
        video_path,
        {
            **review_scene_payload,
            "shot_plan": shot_plan_payload,
            "final_stage": "postprocess_normalized_clip",
            "technical_metrics": technical_metrics,
        },
        review_path,
        reference,
    )
    _validate_video_decision(review)
    if (review.get("video_sha256", input_digest) != input_digest
            or file_hash(Path(video_path)) != input_digest):
        review.update(status="error", error="Video changed during final review")
    final_review = {
        "path": video_path,
        "video_sha256": input_digest,
        "status": review.get("status"),
        "average": review.get("average", 0),
        "review_path": str(review_path),
        "scene": {"scene_number": scene.scene_number},
        "provider_metadata": quality_report.get("selected_provider_metadata", {})
        if isinstance(quality_report.get("selected_provider_metadata"), dict) else {},
    }
    if union_mode:
        final_review["shot_plan"] = shot_plan_payload
    gate_scores = _video_gate_scores(review)
    if gate_scores:
        final_review["gate_scores"] = gate_scores
    final_review["gate_evidence_complete"] = _video_gate_evidence_complete(review)
    platform_score = _video_platform_score(review)
    if platform_score is not None:
        final_review["platform_score"] = platform_score
    aesthetic_gate = _video_aesthetic_gate_summary(review)
    if aesthetic_gate:
        final_review["video_aesthetic_gate"] = aesthetic_gate
    reference_gate = _platform_reference_gate_summary(review)
    if reference_gate:
        final_review["platform_reference_gate"] = reference_gate
        final_review["platform_reference_score"] = reference_gate.get("average", 0)
    distinctiveness_gate = _video_character_distinctiveness_gate_summary(review, review_scene_payload)
    if distinctiveness_gate:
        final_review["character_distinctiveness_gate"] = distinctiveness_gate
        final_review["character_distinctiveness_score"] = distinctiveness_gate.get("average", 0)
    performance_gate = _video_performance_gate_summary(review, review_scene_payload)
    if performance_gate:
        final_review["video_performance_gate"] = performance_gate
        final_review["video_performance_score"] = performance_gate.get("average", 0)
    final_review["technical_metrics"] = technical_metrics
    final_review["request_contract_audit"] = request_contract_audit
    final_review["postprocess_container_conversion"] = (
        "postprocess_container_conversion" in (request_contract_audit.get("checked") or [])
        if isinstance(request_contract_audit, dict) else False
    )
    if isinstance(technical_metrics.get("technical_score"), (int, float)):
        final_review["technical_score"] = technical_metrics["technical_score"]
    if mismatch := _story_mismatch_message(review):
        final_review["story_mismatch"] = mismatch
    if review.get("error"):
        final_review["error"] = review["error"]
    quality_report["video_sha256"] = final_review["video_sha256"]
    quality_report["final_video_review"] = final_review
    gate_ok, gate_scores = _video_gate_passes(final_review)
    aesthetic_ok = _video_aesthetic_gate_passes(final_review)
    reference_ok = _platform_reference_gate_passes(final_review)
    distinctiveness_ok = _video_character_distinctiveness_gate_passes(final_review)
    performance_ok = _video_performance_gate_passes(final_review)
    platform_score = final_review.get("platform_score")
    acceptance_error = _final_video_acceptance_error(
        final_review,
        gate_ok,
        aesthetic_ok,
        reference_ok,
        distinctiveness_ok,
        performance_ok,
        platform_score,
        final_review.get("technical_score"),
        enforce_technical_evidence=True,
    )
    missing_decision = final_review["status"] not in ("passed", "needs_review")
    if missing_decision:
        acceptance_error = final_review.get("error") or acceptance_error or "Final video review is unavailable"
    if acceptance_error:
        final_review["status"] = "error" if missing_decision else "needs_review"
        final_review["error"] = acceptance_error
        quality_report["status"] = "needs_review"
        quality_report["error"] = acceptance_error
        quality_report["repair_queue"] = build_repair_queue(
            {"status": "needs_review", "candidates": [final_review]}, "video",
        )
    quality_report["generation_run_evidence"] = build_video_generation_evidence(quality_report)
    write_report(Path(video_path).with_suffix(".quality.json"), quality_report)
    if acceptance_error and (
        missing_decision or settings.GENERATION_REQUIRE_VIDEO_REVIEW
        or _required_video_evidence_error(final_review, final=True)
    ):
        raise ReviewError(acceptance_error)
    return quality_report


def _first_frame_review_error(review: dict, metadata: dict, metrics: dict) -> str | None:
    """Require observable evidence for script goals conveyed by the first frame and prompt."""
    required = set(metadata.get("first_frame_review_requirements") or [])
    if not required:
        return None
    if "identity_reference" in required or "multi_character" in required:
        opening = metrics.get("start_frame_reference") or {}
        score = opening.get("score")
        if (opening.get("status") != "available" or isinstance(score, bool)
                or not isinstance(score, (int, float)) or not isfinite(score)
                or score < settings.GENERATION_VIDEO_START_FRAME_REFERENCE_MIN_SCORE
                or review.get("gate_evidence_complete") is not True):
            return "First-frame identity evidence is missing or below threshold"
    if "multi_character" in required and not _video_summary_gate_passes(review.get("character_distinctiveness_gate") or {}):
        return "First-frame multi-character shot requires a passing character distinctiveness review"
    if required.intersection({"motion_control", "performance_control"}):
        if not _video_summary_gate_passes(review.get("video_performance_gate") or {}):
            return "First-frame motion or performance shot requires a passing performance review"
    if "motion_control" in required:
        energy = metrics.get("motion_energy")
        if isinstance(energy, bool) or not isinstance(energy, (float, int)) or not isfinite(energy) or energy < 0.4:
            return "First-frame action shot lacks measurable motion"
    return None


def _required_video_evidence_error(review: dict, *, final: bool = False) -> str | None:
    """Explicit identity and motion checks apply independently of optional editorial review."""
    metrics = review.get("technical_metrics")
    if isinstance(metrics, dict) and "face_identity_audit" in metrics:
        audit = metrics["face_identity_audit"]
        if not isinstance(audit, dict) or audit.get("status") != "passed":
            reason = (audit.get("error") or audit.get("status")) if isinstance(audit, dict) else None
            return "Face identity audit needs review: " + str(reason or "unavailable")
    return _motion_track_error(review, final=final)


def _final_video_acceptance_error(
    final_review: dict,
    gate_ok: bool,
    aesthetic_ok: bool,
    reference_ok: bool,
    distinctiveness_ok: bool,
    performance_ok: bool,
    platform_score,
    technical_score=None,
    *,
    enforce_technical_evidence: bool = False,
    final: bool = True,
) -> str | None:
    technical_metrics = (
        final_review.get("technical_metrics")
        if isinstance(final_review.get("technical_metrics"), dict)
        else {}
    )
    required_error = _required_video_evidence_error(final_review, final=final)
    if required_error:
        return required_error
    temporal_error = temporal_sample_evidence_error(technical_metrics, context="Final normalized video")
    if temporal_error:
        return temporal_error
    if (
        enforce_technical_evidence
        and settings.GENERATION_REQUIRE_VIDEO_REVIEW
        and technical_metrics.get("status") == "unavailable"
    ):
        return (
            "Final normalized video technical metrics are unavailable: "
            f"{technical_metrics.get('error') or 'ffprobe/OpenCV could not inspect the video'}"
        )
    request_contract_audit = final_review.get("request_contract_audit")
    if isinstance(request_contract_audit, dict) and request_contract_audit.get("status") == "needs_review":
        issue = (request_contract_audit.get("issues") or [{}])[0]
        return f"Video output contract failed: {issue.get('message') or 'provider output drifted from the requested contract'}"
    if technical_metrics.get("audio_present") is True:
        audio_signal_status = technical_metrics.get("audio_signal_status")
        if audio_signal_status in {"near_silent", "unavailable"}:
            return (
                "Final normalized video audio signal is not usable: "
                f"{audio_signal_status}"
            )
        if technical_metrics.get("audio_clipping_status") == "clipped":
            return "Final normalized video audio signal is clipped at digital full scale"
        true_peak_db = technical_metrics.get("audio_true_peak_db")
        if (
            isinstance(true_peak_db, (int, float))
            and true_peak_db > settings.GENERATION_VIDEO_AUDIO_TRUE_PEAK_MAX_DB
        ):
            return (
                "Final normalized video true peak is too hot: "
                f"audio_true_peak_db={true_peak_db:.2f}, maximum="
                f"{settings.GENERATION_VIDEO_AUDIO_TRUE_PEAK_MAX_DB:.2f}"
            )
        integrated_lufs = technical_metrics.get("audio_integrated_lufs")
        if isinstance(integrated_lufs, (int, float)):
            if integrated_lufs < settings.GENERATION_VIDEO_AUDIO_INTEGRATED_LUFS_MIN:
                return (
                    "Final normalized video integrated loudness is too quiet: "
                    f"audio_integrated_lufs={integrated_lufs:.2f}, minimum="
                    f"{settings.GENERATION_VIDEO_AUDIO_INTEGRATED_LUFS_MIN:.2f}"
                )
            if integrated_lufs > settings.GENERATION_VIDEO_AUDIO_INTEGRATED_LUFS_MAX:
                return (
                    "Final normalized video integrated loudness is too loud: "
                    f"audio_integrated_lufs={integrated_lufs:.2f}, maximum="
                    f"{settings.GENERATION_VIDEO_AUDIO_INTEGRATED_LUFS_MAX:.2f}"
                )
        audio_start_delta = technical_metrics.get("audio_video_start_delta_seconds")
        if (
            isinstance(audio_start_delta, (int, float))
            and abs(float(audio_start_delta)) > settings.GENERATION_VIDEO_AUDIO_SYNC_TOLERANCE_SECONDS
        ):
            return (
                "Final normalized video audio/video start offset is out of sync by "
                f"{abs(float(audio_start_delta)):.3f}s"
            )
        audio_duration_delta = technical_metrics.get("audio_duration_delta_seconds")
        if (
            isinstance(audio_duration_delta, (int, float))
            and abs(float(audio_duration_delta)) > settings.GENERATION_VIDEO_AUDIO_SYNC_TOLERANCE_SECONDS
        ):
            return (
                "Final normalized video audio duration is out of sync by "
                f"{abs(float(audio_duration_delta)):.3f}s"
            )
    if technical_metrics.get("audio_expected") is True and technical_metrics.get("audio_quality_status") != "passed":
        return (
            "Final normalized video native-audio check failed: "
            f"{technical_metrics.get('audio_quality_status') or 'audio stream unavailable'}"
        )
    alignment = technical_metrics.get("audio_visual_alignment")
    if technical_metrics.get("audio_present") is True and isinstance(alignment, dict):
        if (
            enforce_technical_evidence
            and settings.GENERATION_REQUIRE_VIDEO_REVIEW
            and alignment.get("status") != "available"
        ):
            return (
                "Final normalized video audio/visual alignment evidence is unavailable: "
                f"{alignment.get('error') or alignment.get('status') or 'unknown'}"
            )
        alignment_score = alignment.get("score")
        if (
            isinstance(alignment_score, (int, float))
            and alignment_score < settings.GENERATION_VIDEO_AUDIO_VISUAL_ALIGNMENT_MIN_SCORE
        ):
            return (
                "Final normalized video audio/visual alignment score "
                f"{alignment_score} is below "
                f"{settings.GENERATION_VIDEO_AUDIO_VISUAL_ALIGNMENT_MIN_SCORE}"
            )
    max_black_run_seconds = technical_metrics.get("max_black_run_seconds")
    if (
        isinstance(max_black_run_seconds, (int, float))
        and max_black_run_seconds > settings.GENERATION_VIDEO_MAX_BLACK_SECONDS
    ):
        return (
            "Final normalized video contains a black-frame run of "
            f"{max_black_run_seconds:.3f}s, above "
            f"{settings.GENERATION_VIDEO_MAX_BLACK_SECONDS}s"
        )
    black_frame_ratio = technical_metrics.get("black_frame_ratio")
    if (
        isinstance(black_frame_ratio, (int, float))
        and black_frame_ratio > settings.GENERATION_VIDEO_MAX_BLACK_FRAME_RATIO
    ):
        return (
            "Final normalized video contains too many black frames: "
            f"black_frame_ratio={black_frame_ratio:.3f}, "
            f"limit={settings.GENERATION_VIDEO_MAX_BLACK_FRAME_RATIO:.3f}"
        )
    max_static_run_seconds = technical_metrics.get("max_static_run_seconds")
    motion_energy = technical_metrics.get("motion_energy")
    if (
        isinstance(max_static_run_seconds, (int, float))
        and max_static_run_seconds > settings.GENERATION_VIDEO_MAX_STATIC_RUN_SECONDS
        and isinstance(motion_energy, (int, float))
        and motion_energy < 0.4
    ):
        return (
            "Final normalized video contains a frozen/static run of "
            f"{max_static_run_seconds:.3f}s with motion_energy={motion_energy:.3f}"
        )
    brightness_step_p95 = technical_metrics.get("brightness_step_p95")
    if (
        isinstance(brightness_step_p95, (int, float))
        and brightness_step_p95 > settings.GENERATION_VIDEO_MAX_BRIGHTNESS_STEP_P95
    ):
        return (
            "video temporal exposure jumps: brightness_step_p95="
            f"{brightness_step_p95:.3f}, limit={settings.GENERATION_VIDEO_MAX_BRIGHTNESS_STEP_P95:.3f}"
        )
    motion_jitter_ratio = technical_metrics.get("motion_jitter_ratio")
    if (
        isinstance(motion_jitter_ratio, (int, float))
        and motion_jitter_ratio > settings.GENERATION_VIDEO_MAX_MOTION_JITTER_RATIO
    ):
        return (
            "video motion cadence is unstable: motion_jitter_ratio="
            f"{motion_jitter_ratio:.3f}, limit={settings.GENERATION_VIDEO_MAX_MOTION_JITTER_RATIO:.3f}"
        )
    temporal_jump_ratio = technical_metrics.get("temporal_jump_ratio")
    if (
        isinstance(temporal_jump_ratio, (int, float))
        and temporal_jump_ratio > settings.GENERATION_VIDEO_MAX_TEMPORAL_JUMP_RATIO
    ):
        return (
            "Final normalized video has repeated temporal visual resets: "
            f"temporal_jump_ratio={temporal_jump_ratio:.3f}, "
            f"limit={settings.GENERATION_VIDEO_MAX_TEMPORAL_JUMP_RATIO:.3f}"
        )
    temporal_jump_p95 = technical_metrics.get("temporal_jump_p95")
    if (
        isinstance(temporal_jump_p95, (int, float))
        and temporal_jump_p95 > settings.GENERATION_VIDEO_MAX_TEMPORAL_JUMP_P95
    ):
        return (
            "Final normalized video has an extreme temporal visual reset: "
            f"temporal_jump_p95={temporal_jump_p95:.3f}, "
            f"limit={settings.GENERATION_VIDEO_MAX_TEMPORAL_JUMP_P95:.3f}"
        )
    start_frame_reference = technical_metrics.get("start_frame_reference")
    if isinstance(start_frame_reference, dict):
        reference_status = start_frame_reference.get("status")
        if (
            enforce_technical_evidence
            and settings.GENERATION_REQUIRE_VIDEO_REVIEW
            and "reference image" in str(start_frame_reference.get("error") or "").lower()
            and reference_status != "available"
        ):
            return (
                "Final normalized video opening frame reference evidence is unavailable: "
                f"{start_frame_reference.get('error') or reference_status or 'unknown'}"
            )
        if reference_status == "available":
            start_frame_score = start_frame_reference.get("score")
            if (
                isinstance(start_frame_score, (int, float))
                and start_frame_score < settings.GENERATION_VIDEO_START_FRAME_REFERENCE_MIN_SCORE
            ):
                return (
                    "Final normalized video opening frame reference score "
                    f"{start_frame_score} is below "
                    f"{settings.GENERATION_VIDEO_START_FRAME_REFERENCE_MIN_SCORE}"
                )
    end_frame_reference = technical_metrics.get("end_frame_reference")
    if isinstance(end_frame_reference, dict):
        reference_status = end_frame_reference.get("status")
        if (
            enforce_technical_evidence
            and settings.GENERATION_REQUIRE_VIDEO_REVIEW
            and "reference image" in str(end_frame_reference.get("error") or "").lower()
            and reference_status != "available"
        ):
            return (
                "Final normalized video ending frame reference evidence is unavailable: "
                f"{end_frame_reference.get('error') or reference_status or 'unknown'}"
            )
        if reference_status == "available":
            end_frame_score = end_frame_reference.get("score")
            if (
                isinstance(end_frame_score, (int, float))
                and end_frame_score < settings.GENERATION_VIDEO_END_FRAME_REFERENCE_MIN_SCORE
            ):
                return (
                    "Final normalized video ending frame reference score "
                    f"{end_frame_score} is below "
                    f"{settings.GENERATION_VIDEO_END_FRAME_REFERENCE_MIN_SCORE}"
                )
    keyframe_references = technical_metrics.get("keyframe_references")
    if isinstance(keyframe_references, list):
        for item in keyframe_references:
            if not isinstance(item, dict):
                continue
            status = item.get("status")
            if enforce_technical_evidence and settings.GENERATION_REQUIRE_VIDEO_REVIEW and status != "available":
                return (
                    "Final normalized video middle-keyframe evidence is unavailable: "
                    f"frame={item.get('frame_index')}, error={item.get('error') or status or 'unknown'}"
                )
            score = item.get("score")
            if (
                status == "available"
                and isinstance(score, (int, float))
                and score < settings.GENERATION_VIDEO_KEYFRAME_REFERENCE_MIN_SCORE
            ):
                return (
                    "Final normalized video middle-keyframe reference score "
                    f"{score} at frame {item.get('frame_index')} is below "
                    f"{settings.GENERATION_VIDEO_KEYFRAME_REFERENCE_MIN_SCORE}"
                )
    provider_metadata = final_review.get("provider_metadata")
    if isinstance(provider_metadata, dict) and provider_metadata.get("provider_name") == "local_omni":
        requirement_error = _first_frame_review_error(final_review, provider_metadata, technical_metrics)
        if requirement_error:
            return requirement_error
    requested_resolution = (
        str(provider_metadata.get("requested_resolution") or "").lower()
        if isinstance(provider_metadata, dict) else ""
    )
    if (
        isinstance(provider_metadata, dict)
        and provider_metadata.get("provider_name") == "seedance_api"
        and requested_resolution in {"1080p", "4k"}
    ):
        provider_pixel_format = str(provider_metadata.get("video_pixel_format") or "").lower()
        final_pixel_format = str(technical_metrics.get("pixel_format") or "").lower()
        provider_high_bit_depth = provider_metadata.get("video_high_bit_depth") is True
        if provider_high_bit_depth and technical_metrics.get("high_bit_depth") is not True:
            return (
                "Final normalized Seedance video lost the provider high-bit-depth format "
                f"for {requested_resolution} (provider={provider_pixel_format or 'unknown'}, "
                f"final={final_pixel_format or 'unknown'})"
            )
        provider_chroma_rank = _pixel_format_chroma_rank(provider_pixel_format)
        final_chroma_rank = _pixel_format_chroma_rank(final_pixel_format)
        if provider_chroma_rank and final_chroma_rank < provider_chroma_rank:
            return (
                "Final normalized Seedance video lost provider chroma fidelity "
                f"for {requested_resolution} (provider={provider_pixel_format}, "
                f"final={final_pixel_format or 'unknown'})"
            )
    if final_review.get("status") != "passed":
        if final_review.get("story_mismatch"):
            return final_review["story_mismatch"]
        return f"Final normalized video review status={final_review.get('status') or 'unknown'}"
    if final_review.get("average", 0) < settings.GENERATION_VIDEO_MIN_SCORE:
        return (
            f"Final normalized video score {final_review.get('average', 0)} is below "
            f"{settings.GENERATION_VIDEO_MIN_SCORE}"
        )
    if not gate_ok:
        return f"Final normalized video gate scores are below threshold: {final_review.get('gate_scores') or {}}"
    if settings.GENERATION_REQUIRE_VIDEO_REVIEW and not isinstance(final_review.get("video_aesthetic_gate"), dict):
        return "Final normalized video is missing video aesthetic feature scores from local VLM review"
    if not aesthetic_ok:
        return "Final normalized video aesthetic feature gate did not pass"
    if settings.GENERATION_REQUIRE_VIDEO_REVIEW and not isinstance(final_review.get("platform_reference_gate"), dict):
        return "Final normalized video is missing platform reference feature scores from local VLM review"
    if not reference_ok:
        return "Final normalized video platform reference gate did not pass"
    if not distinctiveness_ok:
        return "Final normalized video character distinctiveness gate did not pass"
    if not performance_ok:
        return "Final normalized video performance gate did not pass"
    if isinstance(platform_score, (int, float)) and platform_score < settings.GENERATION_VIDEO_PLATFORM_MIN_SCORE:
        return (
            f"Final normalized video platform score {platform_score} is below "
            f"{settings.GENERATION_VIDEO_PLATFORM_MIN_SCORE}"
        )
    if isinstance(technical_score, (int, float)) and technical_score < settings.GENERATION_VIDEO_TECHNICAL_MIN_SCORE:
        return (
            f"Final normalized video technical score {technical_score} is below "
            f"{settings.GENERATION_VIDEO_TECHNICAL_MIN_SCORE}"
        )
    return None


def _pixel_format_chroma_rank(pixel_format: str) -> int:
    """Return a comparable chroma-fidelity rank for common YUV formats."""
    normalized = str(pixel_format or "").lower()
    if "444" in normalized:
        return 3
    if "422" in normalized:
        return 2
    if "420" in normalized:
        return 1
    return 0


def _repairable_face(audit: dict) -> bool:
    if audit.get("status") != "needs_review":
        return False
    issues = set(audit.get("blocking_issues") or [])
    if issues - {"identity_drift", "low_face_detail"}:
        return False
    detection = audit.get("detection_ratio")
    safe = audit.get("safe_frame_ratio")
    p10 = audit.get("similarity_p10", 1)
    if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value)
           for value in (detection, safe, p10)):
        return False
    return (settings.FACE_IDENTITY_MIN_DETECTION_RATIO <= detection <= 1
            and settings.FACE_IDENTITY_MIN_SAFE_FRAME_RATIO <= safe <= 1
            and (bool(issues) or p10 < settings.FACE_IDENTITY_MIN_SIMILARITY))


def _video_repair_action_from_candidates(candidates: list[dict]) -> str | None:
    """Infer the next automatic video repair action from failed candidate reviews."""
    # Dedup records have no review and may carry the failed shot's metrics.
    usable = [item for item in candidates if item.get("status") not in ("error", "duplicate")]
    if not usable:
        return None
    best = max(usable, key=_video_candidate_rank)
    metrics = best.get("technical_metrics") or {}
    audit = metrics.get("face_identity_audit") or {}
    if ("face_position_jump" in (audit.get("blocking_issues") or [])
            or (metrics.get("motion_jitter_ratio") or 0) > settings.GENERATION_VIDEO_MAX_MOTION_JITTER_RATIO):
        return "lower_motion_and_regenerate_video"
    queue = build_repair_queue(
        {"status": "needs_review", "candidates": [best]},
        "video",
    )
    for item in queue:
        if item.get("execution") == "auto" and item.get("action") in {
            "lower_motion_and_regenerate_video",
            "increase_motion_and_regenerate_video",
            "regenerate_video_with_performance_direction",
            "refine_video_commercial_aesthetic",
            "refine_final_composition_finish",
        }:
            return str(item["action"])
    return None


def _video_candidate_passes(candidate: dict) -> bool:
    return _final_video_acceptance_error(
        candidate,
        _video_gate_passes(candidate)[0],
        _video_aesthetic_gate_passes(candidate),
        _platform_reference_gate_passes(candidate),
        _video_character_distinctiveness_gate_passes(candidate),
        _video_performance_gate_passes(candidate),
        candidate.get("platform_score"),
        candidate.get("technical_score"),
        enforce_technical_evidence=settings.GENERATION_REQUIRE_VIDEO_REVIEW,
        final=False,
    ) is None and _driving_motion_gate_passes(candidate)


def _driving_motion_expected(candidate: dict) -> bool:
    metadata = candidate.get("provider_metadata") if isinstance(candidate.get("provider_metadata"), dict) else {}
    contract = metadata.get("request_contract") if isinstance(metadata.get("request_contract"), dict) else {}
    route = contract.get("local_engine_route") if isinstance(contract.get("local_engine_route"), dict) else {}
    profile = str(route.get("model_profile") or "").strip().lower()
    required = set(route.get("requested_capabilities") or [])
    return profile in {"wan_2_2_animate", "hunyuan_custom"} and "motion_control" in required


def _driving_motion_gate_passes(candidate: dict) -> bool:
    if not _driving_motion_expected(candidate):
        return True
    metrics = candidate.get("technical_metrics") if isinstance(candidate.get("technical_metrics"), dict) else {}
    adherence = metrics.get("driving_motion_reference") if isinstance(metrics.get("driving_motion_reference"), dict) else {}
    score = adherence.get("score")
    if (
        adherence.get("spatial_evidence_status") == "available"
        and isinstance(adherence.get("direction_similarity"), (int, float))
        and not isinstance(adherence.get("direction_similarity"), bool)
        and float(adherence["direction_similarity"])
        < settings.GENERATION_VIDEO_DRIVING_MOTION_MIN_DIRECTION_SIMILARITY
    ):
        return False
    return bool(
        adherence.get("status") == "available"
        and isinstance(score, (int, float))
        and not isinstance(score, bool)
        and isfinite(float(score))
        and float(score) >= settings.GENERATION_VIDEO_DRIVING_MOTION_MIN_SCORE
    )


def _video_candidate_rank(candidate: dict) -> tuple:
    metrics = candidate.get("technical_metrics")
    motion = metrics.get("driving_motion_reference") if isinstance(metrics, dict) else None
    pose = motion.get("pose") if isinstance(motion, dict) else None
    return (
        _video_candidate_passes(candidate),
        not _required_video_evidence_error(candidate),
        _driving_motion_gate_passes(candidate),
        _video_gate_passes(candidate)[0],
        _video_aesthetic_gate_passes(candidate),
        _platform_reference_gate_passes(candidate),
        _video_character_distinctiveness_gate_passes(candidate),
        _video_performance_gate_passes(candidate),
        _video_critical_floor_score(candidate) or 0,
        pose["similarity"] if pose_review.matches(pose) else 0,
        _video_continuity_reference_score(candidate),
        _video_audio_visual_score(candidate),
        _video_selection_score(candidate),
        candidate.get("average", 0),
    )


def _video_continuity_reference_score(candidate: dict) -> float:
    """Return measured prior-shot continuity for candidate tie-breaking."""
    metrics = candidate.get("technical_metrics")
    reference = metrics.get("continuity_reference") if isinstance(metrics, dict) else None
    score = reference.get("score") if isinstance(reference, dict) else None
    return float(score) if isinstance(score, (int, float)) else 0.0


def _video_audio_visual_score(candidate: dict) -> float:
    """Return measured audio/action timing for candidate tie-breaking."""
    metrics = candidate.get("technical_metrics")
    alignment = metrics.get("audio_visual_alignment") if isinstance(metrics, dict) else None
    score = alignment.get("score") if isinstance(alignment, dict) else None
    return float(score) if isinstance(score, (int, float)) else 0.0


def _candidate_digest(path: str | Path) -> str | None:
    try:
        source = Path(path)
        return file_hash(source) if source.is_file() and source.stat().st_size else None
    except (OSError, ValueError, TypeError):
        return None


def _copy_reviewed_candidate(source: Path, target: Path, digest: str) -> None:
    """Verify the bytes actually copied, keeping an existing take intact on failure."""
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = target.with_name(f".{target.name}.{uuid4().hex}.copy")
    try:
        shutil.copyfile(source, staged)
        if _candidate_digest(staged) != digest:
            raise ReviewError("Selected video changed while copying the reviewed candidate")
        staged.replace(target)
    finally:
        remove_temporary_file(staged)


def _select_best_video_candidate(
    candidates: list[dict],
    final_path: str,
    report_path: Path,
    quality_budget: dict | None = None,
) -> tuple[str, dict]:
    if not candidates:
        raise ReviewError("No video candidates were generated")
    # Optional editorial gates still need a review decision. Failed generations
    # can even point at stale files left by an earlier run at the same path.
    reviewed, skipped = [], []
    for candidate in candidates:
        _validate_video_decision(candidate)
        if candidate.get("status") in ("passed", "needs_review"):
            digest = _candidate_digest(candidate.get("path"))
            if not digest or candidate.get("reviewed_sha256", digest) != digest:
                candidate.update(status="error", error="Video candidate missing or changed after review")
            else:
                candidate["reviewed_sha256"] = digest
        if candidate.get("status") not in ("passed", "needs_review"):
            skipped.append(candidate)
            continue
        _attach_video_technical_metrics(candidate)
        candidate["critical_floor_score"] = _video_critical_floor_score(candidate)
        candidate["selection_components"] = _video_selection_components(candidate)
        candidate["selection_score"] = _video_selection_score(candidate)
        reviewed.append(candidate)
    if not reviewed:
        report = {
            "kind": "video_candidate_selection",
            "status": "review_unavailable",
            "error": "All video candidate reviews failed",
            "candidates": candidates,
            "quality_budget": quality_budget or {},
        }
        report["generation_run_evidence"] = build_video_generation_evidence(report)
        attach_repair_queue(report, "video")
        write_report(report_path, report)
        raise ReviewError(report["error"])
    ranked = sorted(reviewed, key=_video_candidate_rank, reverse=True) + skipped
    best = ranked[0]
    gate_ok, gate_scores = _video_gate_passes(best)
    aesthetic_gate = best.get("video_aesthetic_gate")
    reference_gate = best.get("platform_reference_gate")
    distinctiveness_gate = best.get("character_distinctiveness_gate")
    performance_gate = best.get("video_performance_gate")
    platform_score = best.get("platform_score")
    report = {
        "kind": "video_candidate_selection",
        "status": "passed" if _video_candidate_passes(best) else "needs_review",
        "selected_path": best["path"],
        "selected_average": best.get("average", 0),
        "selected_platform_score": platform_score,
        "selected_technical_score": best.get("technical_score"),
        "selected_critical_floor_score": best.get("critical_floor_score"),
        "selected_selection_score": best.get("selection_score"),
        "selected_provider_metadata": best.get("provider_metadata", {}),
        "min_average": settings.GENERATION_VIDEO_MIN_SCORE,
        "min_identity_score": settings.GENERATION_VIDEO_IDENTITY_MIN_SCORE,
        "min_temporal_score": settings.GENERATION_VIDEO_TEMPORAL_MIN_SCORE,
        "min_platform_score": settings.GENERATION_VIDEO_PLATFORM_MIN_SCORE,
        "min_audio_visual_alignment_score": settings.GENERATION_VIDEO_AUDIO_VISUAL_ALIGNMENT_MIN_SCORE,
        "min_driving_motion_score": settings.GENERATION_VIDEO_DRIVING_MOTION_MIN_SCORE,
        "selected_gate_scores": gate_scores,
        "selected_video_aesthetic_gate": aesthetic_gate,
        "selected_platform_reference_gate": reference_gate,
        "selected_character_distinctiveness_gate": distinctiveness_gate,
        "selected_video_performance_gate": performance_gate,
        "selected_driving_motion_reference": (
            best.get("technical_metrics", {}).get("driving_motion_reference")
            if isinstance(best.get("technical_metrics"), dict) else None
        ),
        "candidates": ranked,
    }
    if quality_budget:
        report["quality_budget"] = quality_budget
        if isinstance(quality_budget.get("engine_diversity"), dict):
            report["engine_diversity"] = quality_budget["engine_diversity"]
    required_error = _required_video_evidence_error(best)
    if required_error:
        report["error"] = required_error
    elif best.get("status") != "passed":
        report["error"] = best.get("story_mismatch") or f"Selected video review status={best.get('status') or 'unknown'}"
    elif (
        settings.GENERATION_REQUIRE_VIDEO_REVIEW
        and isinstance(best.get("technical_metrics"), dict)
        and best["technical_metrics"].get("status") == "unavailable"
    ):
        report["error"] = (
            "Selected video technical metrics are unavailable: "
            f"{best['technical_metrics'].get('error') or 'ffprobe/OpenCV could not inspect the video'}"
        )
    elif not gate_ok:
        report["error"] = f"Selected video gate scores are below threshold: {gate_scores}"
    elif platform_score is not None and platform_score < settings.GENERATION_VIDEO_PLATFORM_MIN_SCORE:
        report["error"] = (
            f"Best video platform score {platform_score} is below "
            f"{settings.GENERATION_VIDEO_PLATFORM_MIN_SCORE}"
        )
    elif best.get("average", 0) < settings.GENERATION_VIDEO_MIN_SCORE:
        report["error"] = (
            f"Best video score {best.get('average', 0)} is below "
            f"{settings.GENERATION_VIDEO_MIN_SCORE}"
        )
    elif (
        isinstance(best.get("technical_score"), (int, float))
        and best["technical_score"] < settings.GENERATION_VIDEO_TECHNICAL_MIN_SCORE
    ):
        report["error"] = (
            f"Best video technical score {best['technical_score']} is below "
            f"{settings.GENERATION_VIDEO_TECHNICAL_MIN_SCORE}"
        )
    elif not _driving_motion_gate_passes(best):
        report["error"] = (
            "Selected video did not follow the explicit driving-video motion trajectory: "
            f"{report.get('selected_driving_motion_reference')}"
        )
    elif settings.GENERATION_REQUIRE_VIDEO_REVIEW and not isinstance(aesthetic_gate, dict):
        report["error"] = "Selected video is missing video aesthetic feature scores from local VLM review"
    elif settings.GENERATION_REQUIRE_VIDEO_REVIEW and not isinstance(reference_gate, dict):
        report["error"] = "Selected video is missing platform reference feature scores from local VLM review"
    elif isinstance(aesthetic_gate, dict) and aesthetic_gate.get("status") != "passed":
        report["error"] = "Selected video aesthetic feature gate did not pass"
    elif isinstance(reference_gate, dict) and reference_gate.get("status") != "passed":
        report["error"] = "Selected video platform reference gate did not pass"
    elif isinstance(distinctiveness_gate, dict) and distinctiveness_gate.get("status") != "passed":
        report["error"] = "Selected video character distinctiveness gate did not pass"
    elif isinstance(performance_gate, dict) and performance_gate.get("status") != "passed":
        report["error"] = "Selected video performance gate did not pass"
    if report["status"] != "passed" and (settings.GENERATION_REQUIRE_VIDEO_REVIEW or required_error):
        report["generation_run_evidence"] = build_video_generation_evidence(report)
        attach_repair_queue(report, "video")
        write_report(report_path, report)
        raise ReviewError(
            f"Video candidates failed quality gate: average={best.get('average', 0)}, "
            f"required={settings.GENERATION_VIDEO_MIN_SCORE}, gates={gate_scores}, "
            f"reason={report.get('error')}, report={report_path}"
        )
    _copy_reviewed_candidate(Path(best["path"]), Path(final_path), best["reviewed_sha256"])
    report["promoted_path"] = final_path
    report["selected_sha256"] = best["reviewed_sha256"]
    report["generation_run_evidence"] = build_video_generation_evidence(report)
    if report["status"] != "passed":
        attach_repair_queue(report, "video")
    write_report(report_path, report)
    return final_path, report


def _candidate_local_engine_id(candidate: dict) -> str | None:
    engine_id = candidate.get("local_engine_id")
    if engine_id:
        return str(engine_id)
    metadata = candidate.get("provider_metadata")
    if not isinstance(metadata, dict):
        return None
    request_contract = metadata.get("request_contract")
    if not isinstance(request_contract, dict):
        return None
    route = request_contract.get("local_engine_route")
    if not isinstance(route, dict) or not route.get("engine_id"):
        return None
    return str(route["engine_id"])


def _local_engine_diversity_summary(svd_service, candidates: list[dict]) -> dict | None:
    routes = getattr(svd_service, "local_engine_routes", None)
    if not isinstance(routes, list) or not routes:
        return None
    eligible = [
        str(route["engine_id"])
        for route in routes
        if isinstance(route, dict) and route.get("engine_id")
    ]
    if not eligible:
        return None
    counts = {engine_id: 0 for engine_id in eligible}
    unknown_attempts = 0
    for candidate in candidates:
        engine_id = _candidate_local_engine_id(candidate)
        if engine_id in counts:
            counts[engine_id] += 1
        elif engine_id:
            counts[engine_id] = counts.get(engine_id, 0) + 1
        else:
            unknown_attempts += 1
    attempted = [engine_id for engine_id in eligible if counts.get(engine_id, 0) > 0]
    missing = [engine_id for engine_id in eligible if counts.get(engine_id, 0) == 0]
    return {
        "eligible_engine_ids": eligible,
        "attempted_engine_ids": attempted,
        "missing_engine_ids": missing,
        "candidate_counts": counts,
        "unknown_engine_attempts": unknown_attempts,
        "coverage_complete": not missing,
    }


def _generate_quality_video_candidates(
    svd_service,
    scene: Scene,
    project_id: int | None,
    output_path: str,
    db,
    *,
    num_frames: int,
    fps: int,
    motion_bucket_id: int,
    noise_aug_strength: float,
    shot_plan: VideoShotPlan | None = None,
    repair_action: str | None = None,
    sample_reference: str | None = None,
    selection_path: str | None = None,
    sequence_review: dict | None = None,
) -> tuple[str, dict]:
    shot_plan_payload = sequence_review["shot_plan"] if sequence_review else (shot_plan.as_dict() if shot_plan else None)
    budget = video_quality_budget(repair_action, shot_plan_payload)
    max_refinement_passes = max(0, min(budget.refinement_passes, 4))
    strongest_budget = budget
    reviewer = GenerationReviewService()
    if sequence_review:
        reference = None
        scene_payload = sequence_review
    else:
        reference = sample_reference if project_id is None else _reference_for_scene(scene, project_id, db)
        scene_payload = _scene_review_payload(scene, project_id, db)
    base_quality_pipeline = video_quality_pipeline(shot_plan_payload, repair_action)
    candidate_scene = {
        "scene_number": scene.scene_number,
        "description": scene_payload.get("description", scene.visual_description),
        "dialogue": scene_payload.get("dialogue", scene.dialogue),
        "repair_action": repair_action,
        "visible_characters": scene_payload.get("visible_characters", []),
        "identity_contrast_matrix": scene_payload.get("identity_contrast_matrix", {}),
        "quality_pipeline": base_quality_pipeline.as_dict(),
    }
    candidates = []
    from src.services.svd_service import cleanup_svd_service
    pass_motion, pass_noise = motion_bucket_id, noise_aug_strength
    pass_index = 0
    next_candidate_index = 1
    total_generation_attempts = 0
    duplicate_candidates = 0
    face_repair_attempted = False
    while pass_index <= max_refinement_passes:
        generated = []
        pass_fingerprints: list[tuple[int, dict]] = []
        controlled_digests = {}
        current_repair_action = repair_action or (
            _video_repair_action_from_candidates(candidates) if pass_index else None
        )
        pass_budget = video_quality_budget(current_repair_action, shot_plan_payload)
        if pass_budget.candidate_count >= strongest_budget.candidate_count:
            strongest_budget = pass_budget
        max_refinement_passes = max(max_refinement_passes, max(0, min(pass_budget.refinement_passes, 4)))
        quality_pipeline = video_quality_pipeline(shot_plan_payload, current_repair_action)
        pass_scene = {
            **candidate_scene,
            "repair_action": current_repair_action,
            "quality_pipeline": quality_pipeline.as_dict(),
        }
        # A targeted pass works from the planned settings. Applying the generic
        # damping first would make an increase-motion retry *less* animated.
        if current_repair_action:
            pass_motion, pass_noise = _apply_video_repair_action(
                motion_bucket_id, noise_aug_strength, current_repair_action,
            )
        elif pass_index:
            pass_motion, pass_noise = _refined_video_base_params(pass_motion, pass_noise)
        if hasattr(svd_service, "with_repair_action"):
            svd_service.with_repair_action(current_repair_action)
        try:
            local_routes = getattr(svd_service, "local_engine_routes", None)
            route_count = len(local_routes) if isinstance(local_routes, list) else 0
            target_candidates = min(
                pass_budget.max_candidates,
                max(pass_budget.candidate_count, route_count),
            )
            motion_retry = (
                pass_index > 0 and not repair_action
                and current_repair_action == "lower_motion_and_regenerate_video"
                and any("face_position_jump" in (((item.get("technical_metrics") or {}).get(
                    "face_identity_audit") or {}).get("blocking_issues") or [])
                        for item in candidates if item.get("pass") == pass_index - 1)
            )
            if motion_retry and not route_count:
                target_candidates = 1
            attempt_multiplier = max(1.0, min(float(settings.GENERATION_VIDEO_MAX_ATTEMPT_MULTIPLIER), 3.0))
            max_attempts = max(target_candidates, int(ceil(target_candidates * attempt_multiplier)))
            accepted_candidates = 0
            attempt = 0
            while accepted_candidates < target_candidates and attempt < max_attempts:
                attempt += 1
                total_generation_attempts += 1
                offset = attempt
                index = next_candidate_index
                next_candidate_index += 1
                candidate_path = _candidate_video_path(output_path, index)
                motion, noise = _video_variant_params(pass_motion, pass_noise, offset)
                started = time.monotonic()
                try:
                    generated_path = svd_service.generate_video(
                        image_path=scene.image_path,
                        output_path=candidate_path,
                        num_frames=num_frames,
                        fps=fps,
                        motion_bucket_id=motion,
                        noise_aug_strength=noise,
                    )
                except (ComfyUIWaitTimeout, ComfyUIRecoverableWaitTimeout, GenerationCancelledError):
                    raise
                except (ComfyUIError, GenerationProviderError, SVDError, OSError) as exc:
                    provider = getattr(svd_service, "provider", None)
                    if (
                        getattr(getattr(provider, "name", None), "value", None) == "local_omni"
                        and not isinstance(exc, OmniArtifactError)
                    ):
                        # Resume the same candidate after a transport failure. Moving
                        # to another output path would submit a duplicate GPU job.
                        raise
                    attempted_route = getattr(svd_service, "last_local_engine_route", None)
                    candidates.append({
                        "index": index, "pass": pass_index, "path": candidate_path,
                        "status": "error", "average": 0, "error": str(exc),
                        "stage": "generation", "scene": dict(pass_scene),
                        "local_engine_id": (
                            attempted_route.get("engine_id")
                            if isinstance(attempted_route, dict) else None
                        ),
                        "elapsed_seconds": round(time.monotonic() - started, 2),
                    })
                    continue
                generated_candidate = {
                    "index": index,
                    "pass": pass_index,
                    "path": generated_path,
                    "provider_metadata": {
                        **dict(getattr(svd_service, "last_result_metadata", {}) or {}),
                        **({
                            "provider_name": getattr(
                                getattr(getattr(svd_service, "provider", None), "name", None),
                                "value", None,
                            )
                        } if getattr(getattr(svd_service, "provider", None), "name", None) is not None else {}),
                    },
                    "motion_bucket_id": motion,
                    "noise_aug_strength": noise,
                    "scene": dict(pass_scene),
                    "request": {
                        "image_path": scene.image_path,
                        "end_image": getattr(svd_service, "end_image", None),
                        "keyframe_images": list(getattr(svd_service, "keyframe_images", []) or []),
                        "num_frames": num_frames,
                        "fps": fps,
                        "motion_bucket_id": motion,
                        "noise_aug_strength": noise,
                        "reference_image": reference,
                        "reference_images": list(getattr(svd_service, "reference_images", []) or []),
                        "reference_videos": list(getattr(svd_service, "reference_videos", []) or []),
                        "reference_audios": list(getattr(svd_service, "reference_audios", []) or []),
                        "continuity_reference_image": getattr(svd_service, "continuity_reference_image", None),
                        "sequence_context": getattr(svd_service, "sequence_context", None),
                        "provider": getattr(getattr(svd_service, "provider", None), "name", None).value
                        if getattr(getattr(svd_service, "provider", None), "name", None) is not None
                        and hasattr(getattr(svd_service, "provider", None).name, "value")
                        else None,
                        "character_sheet_references": scene_payload.get("character_sheet_references", []),
                        "identity_contrast_matrix": scene_payload.get("identity_contrast_matrix", {}),
                        "platform_aesthetic_contract": scene_payload.get("platform_aesthetic_contract", {}),
                        "repair_action": current_repair_action,
                        "quality_budget": pass_budget.as_dict(),
                        "quality_pipeline": quality_pipeline.as_dict(),
                    },
                    "shot_plan": shot_plan_payload,
                    "quality_pipeline": quality_pipeline.as_dict(),
                    "repair_action": current_repair_action,
                    "elapsed_seconds": round(time.monotonic() - started, 2),
                }
                metadata = generated_candidate["provider_metadata"]
                submitted = _track_contract(metadata)
                if (submitted.get("local_engine_route") or {}).get("model_profile") in {
                    "wan_2_2_animate", "hunyuan_custom", *ltx_union.PROFILES.values(),
                } and isinstance(metadata.get("reference_videos"), list):
                    generated_candidate["request"]["reference_videos"] = list(metadata["reference_videos"])
                if metadata.get("provider_name") == "local_omni":
                    generated_candidate["request"].update(
                        num_frames=metadata["requested_num_frames"],
                        fps=metadata["request_contract"]["fps"],
                    )
                generated_candidate["source_sha256"] = _candidate_digest(generated_path)
                candidate_metrics = video_candidate_metrics(generated_path)
                duplicate_of = None
                duplicate_distance = None
                if settings.GENERATION_VIDEO_DEDUP_ENABLED and ltx_union.independent_shot(shot_plan_payload):
                    # Different limb directions can share a coarse perceptual hash and motion energy.
                    digest = file_hash(Path(generated_path))
                    duplicate_of = controlled_digests.get(digest)
                    controlled_digests.setdefault(digest, index)
                    if duplicate_of is not None:
                        duplicate_distance = 0.0
                elif settings.GENERATION_VIDEO_DEDUP_ENABLED and candidate_metrics.get("status") == "available":
                    for prior_index, prior_metrics in pass_fingerprints:
                        is_duplicate, distance = video_metrics_are_near_duplicate(
                            candidate_metrics,
                            prior_metrics,
                            max_average_hamming=max(
                                0.0, float(settings.GENERATION_VIDEO_DEDUP_AVERAGE_HAMMING_DISTANCE)
                            ),
                            max_motion_energy_delta=max(
                                0.0, float(settings.GENERATION_VIDEO_DEDUP_MOTION_ENERGY_DELTA)
                            ),
                            max_duration_delta_seconds=max(
                                0.0, float(settings.GENERATION_VIDEO_DEDUP_DURATION_DELTA_SECONDS)
                            ),
                        )
                        if is_duplicate:
                            duplicate_of = prior_index
                            duplicate_distance = distance
                            break
                if duplicate_of is not None:
                    duplicate_candidates += 1
                    candidates.append({
                        **generated_candidate,
                        "status": "duplicate",
                        "average": 0,
                        "stage": "perceptual_dedup",
                        "duplicate_of": duplicate_of,
                        "duplicate_distance": duplicate_distance,
                        "technical_metrics": candidate_metrics,
                    })
                    continue
                if candidate_metrics.get("status") == "available":
                    pass_fingerprints.append((index, candidate_metrics))
                generated_candidate["technical_metrics"] = candidate_metrics
                generated.append(generated_candidate)
                accepted_candidates += 1
        finally:
            release_generation_resources(svd_service)
            cleanup_svd_service()

        pass_candidates = []
        for generated_candidate in generated:
            index = generated_candidate["index"]
            generated_path = generated_candidate["path"]
            review_path = Path(generated_path).with_suffix(".review.json")
            candidate_technical_metrics = generated_candidate.get("technical_metrics") or video_candidate_metrics(generated_path)
            candidate_technical_metrics["start_frame_reference"] = video_start_frame_reference_metrics(
                generated_path, scene.image_path,
            )
            _attach_face_identity_evidence(
                candidate_technical_metrics, generated_path, reference, scene_payload, shot_plan_payload,
            )
            audit = candidate_technical_metrics.get("face_identity_audit") or {}
            if (not face_repair_attempted and settings.FACE_IDENTITY_REPAIR_ENABLED
                    and generated_candidate["provider_metadata"].get("provider_name") == "local_comfyui"
                    and reference and reference != scene.image_path and _repairable_face(audit)):
                face_repair_attempted = True
                result = repair_video_identity(generated_path, scene_payload.get("front_identity_reference") or reference)
                candidate_technical_metrics["face_repair_attempt"] = result
                if result.get("status") == "candidate":
                    # Append once so the normal review loop recomputes all evidence on the new file.
                    generated.append({**generated_candidate, "index": next_candidate_index,
                                      "path": result["output"], "technical_metrics": None,
                                      "source_sha256": _candidate_digest(result["output"]),
                                      "provider_metadata": {**generated_candidate["provider_metadata"],
                                                            "face_repair_source": str(generated_path),
                                                            "video_sha256": file_hash(Path(result["output"]))}})
                    next_candidate_index += 1
            _apply_audio_quality_contract(
                candidate_technical_metrics,
                generated_candidate.get("provider_metadata"),
            )
            if _is_long_form_shot_plan(shot_plan_payload) and candidate_technical_metrics.get("status") == "available":
                candidate_technical_metrics["technical_score"] = video_technical_score(
                    candidate_technical_metrics,
                    duration_low=4.0,
                    duration_high=30.0,
                    duration_soft_low=2.0,
                    duration_soft_high=32.0,
                )
            review = reviewer.review_video(
                generated_path,
                {
                    **scene_payload,
                    "shot_plan": shot_plan_payload,
                    "candidate_index": index,
                    "refinement_pass": generated_candidate["pass"],
                    "motion_bucket_id": generated_candidate["motion_bucket_id"],
                    "noise_aug_strength": generated_candidate["noise_aug_strength"],
                    "repair_action": current_repair_action,
                    "quality_pipeline": quality_pipeline.as_dict(),
                    "technical_metrics": candidate_technical_metrics,
                },
                review_path,
                reference,
            )
            if not isinstance(review, dict):
                review = {"status": "error", "error": "Invalid candidate review response"}
            _validate_video_decision(review)
            digest = generated_candidate["source_sha256"]
            if (not digest or review.get("video_sha256", digest) != digest
                    or _candidate_digest(generated_path) != digest):
                review.update(status="error", error="Candidate changed during measurement or review")
            candidate = {
                "reviewed_sha256": digest,
                "index": index,
                "pass": generated_candidate["pass"],
                "path": generated_path,
                "status": review.get("status"),
                "average": review.get("average", 0),
                "review_path": str(review_path),
                "motion_bucket_id": generated_candidate["motion_bucket_id"],
                "noise_aug_strength": generated_candidate["noise_aug_strength"],
                "scene": generated_candidate["scene"],
                "request": generated_candidate["request"],
                "provider_metadata": generated_candidate.get("provider_metadata", {}),
                "technical_metrics": candidate_technical_metrics,
                "elapsed_seconds": generated_candidate.get("elapsed_seconds"),
            }
            gate_scores = _video_gate_scores(review)
            if gate_scores:
                candidate["gate_scores"] = gate_scores
            candidate["gate_evidence_complete"] = _video_gate_evidence_complete(review)
            platform_score = _video_platform_score(review)
            if platform_score is not None:
                candidate["platform_score"] = platform_score
            aesthetic_gate = _video_aesthetic_gate_summary(review)
            if aesthetic_gate:
                candidate["video_aesthetic_gate"] = aesthetic_gate
            reference_gate = _platform_reference_gate_summary(review)
            if reference_gate:
                candidate["platform_reference_gate"] = reference_gate
                candidate["platform_reference_score"] = reference_gate.get("average", 0)
            distinctiveness_gate = _video_character_distinctiveness_gate_summary(review, scene_payload)
            if distinctiveness_gate:
                candidate["character_distinctiveness_gate"] = distinctiveness_gate
                candidate["character_distinctiveness_score"] = distinctiveness_gate.get("average", 0)
            performance_gate = _video_performance_gate_summary(review, {
                **scene_payload,
                "shot_plan": shot_plan_payload,
            })
            if performance_gate:
                candidate["video_performance_gate"] = performance_gate
                candidate["video_performance_score"] = performance_gate.get("average", 0)
            if current_repair_action:
                candidate["repair_action"] = current_repair_action
            if shot_plan_payload:
                candidate["shot_plan"] = shot_plan_payload
            candidate["quality_pipeline"] = quality_pipeline.as_dict()
            if mismatch := _story_mismatch_message(review):
                candidate["story_mismatch"] = candidate["error"] = mismatch
            if review.get("error"):
                candidate["error"] = review["error"]
            _attach_video_technical_metrics(candidate)
            candidate["selection_score"] = _video_selection_score(candidate)
            candidates.append(candidate)
            pass_candidates.append(candidate)
        if any(_video_candidate_passes(candidate) for candidate in candidates) and pass_index + 1 >= minimum_quality_passes(pass_budget):
            break
        if not any(candidate.get("status") in ("passed", "needs_review") for candidate in pass_candidates):
            break
        if motion_retry and not route_count:
            break
        if pass_index >= max_refinement_passes and max_refinement_passes < 4:
            next_repair_action = repair_action or _video_repair_action_from_candidates(candidates)
            if next_repair_action:
                max_refinement_passes = pass_index + 1
        pass_index += 1
    engine_diversity = _local_engine_diversity_summary(svd_service, candidates)
    return _select_best_video_candidate(
        candidates,
        selection_path or output_path,
        Path(selection_path or output_path).with_suffix(".quality.json"),
        quality_budget={
            **strongest_budget.as_dict(),
            "generation_attempts": total_generation_attempts,
            "duplicate_candidates": duplicate_candidates,
            **({"engine_diversity": engine_diversity} if engine_diversity else {}),
        },
    )


@celery_app.task(bind=True, name="generate_video")
def generate_video_task(
    self,
    scene_id: int,
    project_id: int,
    task_id: int,
    **kwargs,
):
    """Generate a video clip for one scene."""
    logger.info("Start video generation: scene_id={}", scene_id)
    self.update_state(state="PROGRESS", meta={"current": 0, "total": 100, "step": "video_generation"})

    db = next(get_db())
    try:
        scene = db.query(Scene).filter(Scene.id == scene_id).first()
        if not scene or scene.project_id != project_id:
            raise ValueError(f"Scene not found: {scene_id}")
        if not scene.image_path or not Path(scene.image_path).is_file():
            raise ValueError(f"Scene image file is missing: {scene_id}: {scene.image_path or '<empty>'}")

        if is_diagnostic_media(scene.image_path):
            raise ValueError("Diagnostic keyframes are preview-only; regenerate the scene image before production video generation")
        motion_tracks.require_scene_opening(scene)
        selected = False
        source_scene_ids = kwargs.get("_sequence_scene_ids")
        video_path = str(kwargs.get("output_path") or get_scene_video_path(project_id, scene_id))
        published = Path(video_path)

        def commit_shot():
            # The parent owns the database update for a sequence source.
            if not source_scene_ids:
                scene.video_path = video_path
                db.commit()

        self.update_state(state="PROGRESS", meta={"current": 50, "total": 100, "step": "svd_generation"})

        try:
            try:
                from src.services.comfyui_service import get_comfyui_service
                get_comfyui_service().free_memory()
            except Exception as exc:
                logger.warning("Could not ask ComfyUI to free memory before video generation; continuing: {}", exc)
            visible_characters = _visible_characters_for_scene(scene, project_id, db)
            provider_name = _configured_video_provider_name(kwargs)
            shot_plan = VideoDirectorService(
                provider=provider_name,
                duration_override=kwargs.get("duration_seconds", kwargs.get("DURATION_SECONDS")),
            ).plan_scene(
                scene, project_id, visible_characters,
                story_contract=_current_scene_story_contract(scene, project_id, db),
            )
            spatial_contract = _frozen_spatial_contract_for_generation(
                db, project_id, scene.scene_number,
            )
            if spatial_contract:
                # VideoShotPlan is frozen: replace the generated spatial plan
                # with the exact plan approved in the project's asset pack.
                shot_plan = replace(
                    shot_plan,
                    spatial_plan=spatial_contract.get("spatial_plan") or {},
                )
            continuity_contract = _frozen_continuity_contract_for_generation(
                db, project_id, scene.scene_number,
            )
            if continuity_contract:
                shot_plan = replace(
                    shot_plan,
                    director_prompt=_append_prompt_directive(
                        shot_plan.director_prompt,
                        ContinuityAssetPackService.prompt_directive(continuity_contract, phase="opening"),
                    ),
                    end_frame_prompt=_append_prompt_directive(
                        shot_plan.end_frame_prompt,
                        ContinuityAssetPackService.prompt_directive(continuity_contract, phase="ending"),
                    ),
                )
            num_frames = max(kwargs.get("num_frames", settings.SVD_NUM_FRAMES), shot_plan.num_frames)
            fps = kwargs.get("fps", shot_plan.fps)
            if ltx_union.independent_shot(shot_plan.as_dict()):
                if fps != shot_plan.fps or kwargs.get("num_frames", shot_plan.num_frames) != shot_plan.num_frames:
                    raise ValueError("运动控制镜头的帧数和帧率必须与镜头计划一致")
                num_frames = shot_plan.num_frames
            motion_bucket_id = kwargs.get("motion_bucket_id", shot_plan.motion_bucket_id)
            noise_aug_strength = kwargs.get("noise_aug_strength", shot_plan.noise_aug_strength)
            repair_action = kwargs.get("repair_action")
            end_image = None
            middle_keyframes: list[dict] = []
            sequence_level_requested = _sequence_level_multi_shot_enabled(provider_name, kwargs)
            if source_scene_ids and not sequence_level_requested:
                raise ValueError("The provider does not support sequence-level generation")
            local_route = None
            local_routes = ()
            if provider_name == "local_comfyui":
                shot_plan = _resolve_shot_motion_reference(
                    shot_plan,
                    settings.LOCAL_MOTION_REFERENCE_LIBRARY_PATH,
                )
                route_plan = shot_plan.as_dict()
                route_plan.update({
                    "has_performance_audio": not shot_plan.offscreen_dialogue and bool(
                        str(shot_plan.performance_reference_audio or "").strip()
                        or (scene.audio_path and Path(scene.audio_path).is_file())
                    ),
                    "has_motion_reference_video": bool(
                        str(shot_plan.motion_reference_video or "").strip()
                    ),
                })
                local_routes = resolve_local_video_engine_routes(
                    settings.COMFYUI_VIDEO_ENGINE_REGISTRY_PATH,
                    shot_plan=route_plan,
                    has_temporal_keyframes=(
                        "temporal_keyframes" in set(shot_plan.required_engine_capabilities or [])
                    ),
                    available_vram_gb=float(settings.LOCAL_VIDEO_VRAM_BUDGET_GB),
                )
                local_route = local_routes[0] if local_routes else None
                if ltx_union.independent_shot(route_plan) and not local_route:
                    raise ValueError("运动控制镜头需要配置 COMFYUI_VIDEO_ENGINE_REGISTRY_PATH")
            local_conditioning_frames_enabled = bool(
                not local_routes
                or any(route.capabilities.get("temporal_keyframes") for route in local_routes)
            )
            if (
                settings.GENERATION_VIDEO_MID_KEYFRAME_ENABLED
                and provider_name == "local_comfyui"
                and _uses_configured_video_provider(provider_name)
                and not sequence_level_requested
                and local_conditioning_frames_enabled
                and shot_plan.target_duration_seconds >= settings.GENERATION_VIDEO_MID_KEYFRAME_MIN_SECONDS
                and num_frames >= 3
            ):
                keyframe_plan = list(shot_plan.temporal_keyframes or [{
                    "position": settings.GENERATION_VIDEO_MID_KEYFRAME_POSITION,
                    "strength": 0.85,
                    "role": "performance_peak",
                    "prompt": shot_plan.mid_frame_prompt,
                }])[:max(1, int(settings.GENERATION_VIDEO_MAX_MID_KEYFRAMES))]
                previous_index = 0
                temporal_reference = scene.image_path
                for anchor_index, anchor in enumerate(keyframe_plan, start=1):
                    position = float(anchor.get("position", settings.GENERATION_VIDEO_MID_KEYFRAME_POSITION))
                    if not isfinite(position) or not 0.0 < position < 1.0:
                        raise ValueError("Temporal keyframe position must be within (0, 1)")
                    frame_index = max(1, min(num_frames - 2, round((num_frames - 1) * position)))
                    if frame_index <= previous_index:
                        raise ValueError("Temporal keyframe positions must map to strictly increasing frames")
                    middle_path = _generate_mid_frame(
                        scene,
                        project_id,
                        shot_plan,
                        scene_payload=_scene_review_payload(scene, project_id, db),
                        anchor=anchor,
                        anchor_index=anchor_index,
                        reference_image=temporal_reference,
                    )
                    middle_keyframes.append({
                        "path": middle_path,
                        "frame_index": frame_index,
                        "strength": float(anchor.get("strength", 0.85)),
                        "role": str(anchor.get("role") or f"performance_anchor_{anchor_index}"),
                    })
                    previous_index = frame_index
                    temporal_reference = middle_path
            if (
                settings.GENERATION_VIDEO_END_FRAME_ENABLED
                and provider_name != "local_omni"
                and _uses_configured_video_provider(provider_name)
                and not sequence_level_requested
                and (provider_name != "local_comfyui" or local_conditioning_frames_enabled)
            ):
                end_image = _generate_end_frame(
                    scene,
                    project_id,
                    shot_plan,
                    scene_payload=_scene_review_payload(scene, project_id, db),
                    reference_image=(middle_keyframes[-1]["path"] if middle_keyframes else scene.image_path),
                )
            def option(name: str):
                return kwargs.get(name.lower(), kwargs.get(name))

            provider_options = {
                key: value for key, value in {
                    "REQUEST_MODE": option("REQUEST_MODE"),
                    "MULTI_SHOT": option("MULTI_SHOT"),
                    "NATIVE_AUDIO": option("NATIVE_AUDIO"),
                    "SEQUENCE_LEVEL_MULTI_SHOT": option("SEQUENCE_LEVEL_MULTI_SHOT"),
                    "DRAFT": option("DRAFT"),
                    "DRAFT_TASK_ID": option("DRAFT_TASK_ID"),
                    "RESOLUTION": option("RESOLUTION"),
                    "OUTPUT_FORMAT": option("OUTPUT_FORMAT"),
                    "RETURN_LAST_FRAME": option("RETURN_LAST_FRAME"),
                    "CAMERA_FIXED": option("CAMERA_FIXED"),
                    "WATERMARK": option("WATERMARK"),
                    "MODEL": option("MODEL"),
                    "LOCAL_TASK_ID": task_id,
                    "RESUME_FROM_TASK_ID": option("RESUME_FROM_TASK_ID"),
                    "DURATION_SECONDS": option("DURATION_SECONDS"),
                    "SEQUENCE_TIMELINE": option("SEQUENCE_TIMELINE"),
                    "SPATIAL_ASSET_PACK": spatial_contract,
                    "CONTINUITY_ASSET_PACK": continuity_contract,
                }.items() if value is not None
            }
            if local_route is not None:
                route_payload = local_route.as_dict()
                provider_options.update({
                    "WORKFLOW_PATH": local_route.workflow_path,
                    "BINDINGS_PATH": local_route.bindings_path,
                    "LOCAL_ENGINE_ROUTE": route_payload,
                })
            if repair_action == "fix_video_output_contract":
                provider_options = _apply_video_output_contract_repair(provider_name, provider_options)
            provider_ref = {}
            external_progress_callback = kwargs.get("PROVIDER_PROGRESS_CALLBACK")
            last_provider_event_at = 0.0
            last_provider_event_state = None
            last_provider_event_progress = None

            def publish_provider_progress(progress, state, metadata):
                nonlocal last_provider_event_at, last_provider_event_state, last_provider_event_progress
                try:
                    numeric_progress = float(progress)
                except (TypeError, ValueError):
                    return
                if not isfinite(numeric_progress):
                    return
                numeric_progress = max(0.0, min(100.0, numeric_progress))
                now = time.monotonic()
                state_changed = state != last_provider_event_state
                progress_changed = (
                    last_provider_event_progress is None
                    or abs(numeric_progress - last_provider_event_progress) >= 1.0
                )
                if not state_changed and not progress_changed and now - last_provider_event_at < 1.0:
                    return
                last_provider_event_at = now
                last_provider_event_state = state
                last_provider_event_progress = numeric_progress
                metadata = metadata if isinstance(metadata, dict) else {}
                _broadcast_task_event(project_id, {
                    "type": "progress_update",
                    "project_id": project_id,
                    "task_id": str(task_id),
                    "status": "running",
                    "progress": numeric_progress / 100.0,
                    "current_step": f"provider_{state}",
                    "provider_progress": numeric_progress,
                    "provider_stage": f"provider_{state}",
                    "provider_task_id": metadata.get("provider_task_id"),
                    "provider_status": metadata.get("provider_status") or metadata.get("provider_task_status"),
                    "provider_error": metadata.get("provider_error"),
                })

            def report_provider_progress(progress, state):
                generator = provider_ref.get("generator")
                metadata = getattr(generator, "last_result_metadata", {}) if generator else {}
                if callable(external_progress_callback):
                    external_progress_callback(progress, state, metadata)
                publish_provider_progress(progress, state, metadata)
                self.update_state(
                    state="PROGRESS",
                    meta={
                        "current": progress,
                        "total": 100,
                        "step": f"provider_{state}",
                        "provider_task_id": metadata.get("provider_task_id"),
                        "provider_request_submitted": metadata.get("provider_request_submitted"),
                        "provider_status": metadata.get("provider_status") or metadata.get("provider_task_status"),
                        "provider_error": metadata.get("provider_error"),
                    },
                )
            provider_options["PROGRESS_CALLBACK"] = report_provider_progress
            provider_options["CANCELLATION_CHECK"] = lambda: (
                db.query(Task.status).filter(Task.id == task_id).scalar() == TaskStatus.CANCELLED
            )
            video_generator = _build_video_generator(
                scene, shot_plan, provider_name, end_image, provider_options=provider_options,
            )
            if isinstance(video_generator, _ComfyVideoGenerator):
                video_generator.with_keyframe_images(middle_keyframes)
                video_generator.with_local_engine_routes([
                    route.as_dict() for route in local_routes
                ])
            provider_ref["generator"] = video_generator
            sequence_scenes = None
            sequence_review = None
            if sequence_level_requested:
                sequence_scenes = db.query(Scene).filter(
                    Scene.project_id == project_id,
                ).order_by(Scene.scene_number).all()
                if source_scene_ids:
                    selected_ids = set(source_scene_ids)
                    sequence_scenes = [s for s in sequence_scenes if s.id in selected_ids]
                    if [s.id for s in sequence_scenes] != source_scene_ids:
                        raise ValueError("Sequence scene selection changed before generation")
                    if len(sequence_scenes) > 1:
                        sequence_review = _sequence_source_review_payload(
                            sequence_scenes, option("SEQUENCE_TIMELINE"), project_id,
                        )
                if any(ltx_union.independent_scene(item) for item in sequence_scenes):
                    raise ValueError("运动轨迹和参考视频控制镜头不支持合并生成")
                multimodal_refs = _multimodal_references_for_sequence(
                    sequence_scenes, project_id, db, provider_name, option("MODEL"),
                )
            else:
                multimodal_refs = _multimodal_references_for_scene(
                    scene, project_id, db, provider_name, option("MODEL"),
                )
            if provider_name == "local_comfyui":
                if not local_routes:
                    multimodal_refs = _bind_local_engine_conditioning(
                        multimodal_refs,
                        shot_plan,
                        provider_options.get("LOCAL_ENGINE_ROUTE"),
                    )
            if isinstance(video_generator, _ComfyVideoGenerator):
                video_generator.with_multimodal_references(**multimodal_refs)
                video_generator.with_sequence_context(_sequence_context_for_scene(
                    scene, project_id, db, scenes=sequence_scenes,
                ))
                binding_scenes = sequence_scenes or [scene]
                video_generator.with_character_reference_bindings(
                    _character_reference_bindings_for_scenes(
                        binding_scenes, project_id, db, multimodal_refs,
                    )
                )
            # Candidate paths stay deterministic for provider-job recovery and seed derivation.
            # A failed attempt must not overwrite an already published clip or its reviews.
            staging = published.with_name(f".{published.stem}.{uuid4().hex}.take.mp4")
            result_path, quality_report = _generate_quality_video_candidates(
                video_generator,
                scene,
                project_id,
                video_path,
                db,
                num_frames=num_frames,
                fps=fps,
                motion_bucket_id=motion_bucket_id,
                noise_aug_strength=noise_aug_strength,
                shot_plan=shot_plan,
                repair_action=repair_action,
                selection_path=str(staging),
                sequence_review=sequence_review,
            )
            selected = True
            normalized_path = str(staging.with_suffix(".normalized.mp4"))
            normalized = get_video_director_service().normalize_clip(
                result_path,
                normalized_path,
                _normalization_duration_for_provider(
                    provider_name,
                    kwargs.get("request_mode"),
                    kwargs.get("multi_shot"),
                    shot_plan,
                    quality_report,
                    sequence_level_multi_shot=_setting_enabled(
                        kwargs.get("sequence_level_multi_shot", kwargs.get("SEQUENCE_LEVEL_MULTI_SHOT", False))
                    ),
                    source_path=result_path,
                ),
                preserve_audio=_preserve_generated_audio(
                    provider_name,
                    kwargs.get("native_audio"),
                    multimodal_refs,
                ),
                audio_source=(str(scene.audio_path) if provider_name == "local_comfyui"
                              and scene.dialogue and scene.audio_path and Path(scene.audio_path).is_file() else None),
                preserve_provider_quality=provider_name in {"seedance_api", "local_omni"},
                trim_guide_padding=(
                    provider_name == "local_comfyui"
                    or bool(ltx_union.mode(shot_plan.as_dict()))
                ),
            )
            quality_report = _review_final_video_after_postprocess(
                normalized,
                scene,
                project_id,
                db,
                quality_report=quality_report,
                reference=None if sequence_review else _reference_for_scene(scene, project_id, db),
                shot_plan=shot_plan,
                review_payload=sequence_review,
            )
            result_path = normalized
            quality_report["promoted_path"] = result_path
            quality_report["generation_run_evidence"] = build_video_generation_evidence(quality_report)
            continuity_metadata_path = _write_scene_continuity_metadata(
                result_path,
                {
                    **(quality_report.get("selected_provider_metadata") or {} if isinstance(quality_report, dict) else {}),
                    "last_frame_path": _extract_video_last_frame(result_path),
                },
            )
            if continuity_metadata_path:
                quality_report["continuity_metadata_path"] = continuity_metadata_path
            selected_provider_metadata = dict(
                quality_report.get("selected_provider_metadata")
                if isinstance(quality_report, dict)
                and isinstance(quality_report.get("selected_provider_metadata"), dict)
                else {}
            )
            selected_provider_metadata.update({
                "provider_name": provider_name,
                "native_audio_requested": _native_audio_enabled(
                    provider_name, kwargs.get("native_audio")
                ),
            })
            provider_metadata_path = _write_provider_metadata(
                result_path,
                selected_provider_metadata,
            )
            if provider_metadata_path:
                quality_report["provider_metadata_path"] = provider_metadata_path
            try:
                staged = Path(result_path)
                actual = file_hash(staged)
                final = quality_report.get("final_video_review") or {}
                if actual != quality_report.get("video_sha256") or actual != final.get("video_sha256"):
                    raise ReviewError("Video changed after final review")
                if not provider_metadata_path or not staged.with_suffix(".final_review.json").is_file():
                    raise ReviewError("Missing staged provider metadata or final review")
                _write_json_sidecar(staged.with_suffix(".quality.json"), quality_report)
                _publish_sequence_artifacts_atomically([staged], [published], finalize=commit_shot)
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                raise ReviewError(f"Cannot publish the reviewed video and sidecars: {exc}") from exc
            result_path = video_path
            if staged != staging:
                remove_temporary_file(staging)
                remove_temporary_file(staging.with_suffix(".quality.json"))
            logger.info("Published reviewed video for scene {} at {}", scene_id, video_path)
        except Exception as exc:
            if (selected or source_scene_ids or ltx_union.independent_scene(scene)
                    or not _draft_fallback_allowed(exc, locals().get("video_generator"))):
                raise
            duration = get_draft_media_service().estimate_dialogue_duration(scene.dialogue or "")
            logger.warning(
                "Real video generation failed; using draft still-video fallback: scene_id={}, duration={}, error={}",
                scene_id,
                duration,
                exc,
            )
            draft = published.with_name(f".{published.stem}.{uuid4().hex}.draft.mp4")
            try:
                get_draft_media_service().generate_video_from_image(
                    image_path=scene.image_path, output_path=str(draft), duration=duration,
                    fps=kwargs.get("fps", 24),
                )
                if not draft.is_file() or not draft.stat().st_size:
                    raise ValueError("Draft encoder did not produce a clip")
                _publish_sequence_artifacts_atomically([draft], [published], finalize=commit_shot)
                result_path = video_path
            finally:
                remove_temporary_file(draft)

        logger.info("Video generation completed: scene_id={}, path={}", scene_id, result_path)
        return {"scene_id": scene_id, "video_path": result_path, "status": "completed"}
    except Exception as exc:
        db.rollback()
        logger.error("Video generation failed: scene_id={}, error={}", scene_id, exc)
        raise
    finally:
        db.close()


@celery_app.task(bind=True, name="generate_sequence_video")
def generate_sequence_video_task(
    self,
    scene_ids: list[int],
    project_id: int,
    task_id: int,
    **kwargs,
):
    """Generate one provider-level sequence, then publish atomic scene clips."""
    if not scene_ids:
        raise ValueError("A sequence requires at least one scene")
    self.update_state(state="PROGRESS", meta={"current": 0, "total": 100, "step": "sequence_planning"})
    db = next(get_db())
    sequence_path: Path | None = None
    temporary_source: Path | None = None
    sequence_manifest: dict | None = None
    staging_paths: list[Path] = []
    try:
        scenes = db.query(Scene).filter(
            Scene.project_id == project_id,
            Scene.id.in_(scene_ids),
        ).order_by(Scene.scene_number).all()
        if len(scenes) != len(scene_ids):
            raise ValueError("One or more sequence scenes are missing")
        if any(ltx_union.independent_scene(scene) for scene in scenes):
            raise ValueError("运动轨迹和参考视频控制镜头不支持合并生成")
        if any(not scene.image_path or not Path(scene.image_path).is_file() for scene in scenes):
            raise ValueError("Every sequence scene needs a generated keyframe")
        if any(is_diagnostic_media(scene.image_path) for scene in scenes):
            raise ValueError("Diagnostic keyframes are preview-only; regenerate affected scene images before sequence generation")

        provider_name = _configured_video_provider_name(kwargs)
        sequence_duration = _sequence_duration_seconds(provider_name, kwargs)
        segments = build_sequence_timeline(scenes, max_duration_seconds=sequence_duration, exact_duration=True)
        first_scene = scenes[0]
        provider_kwargs = dict(kwargs)
        requested_sequence_path = provider_kwargs.get("sequence_output_path") or provider_kwargs.get(
            "SEQUENCE_OUTPUT_PATH"
        )
        sequence_path = Path(requested_sequence_path) if requested_sequence_path else Path(
            get_scene_video_path(project_id, first_scene.id)
        ).with_name(f"sequence_{task_id}.mp4")
        output_paths = [Path(get_scene_video_path(project_id, scene.id)) for scene in scenes]
        protected_paths = {
            Path(value).resolve()
            for scene, output in zip(scenes, output_paths)
            for value in (output, scene.video_path, scene.image_path, getattr(scene, "audio_path", None))
            if value
        }
        if sequence_path.resolve() in protected_paths:
            raise ValueError("The sequence source must be separate from scene inputs and published shots")
        sequence_manifest = {
            "kind": "sequence_source_manifest",
            "status": "processing",
            "project_id": project_id,
            "task_id": task_id,
            "sequence_output_path": str(sequence_path),
            "scene_ids": list(scene_ids),
            "segments": [segment.as_dict() for segment in segments],
        }
        _write_sequence_manifest(sequence_path, sequence_manifest)
        provider_kwargs.update({
            "multi_shot": True,
            "sequence_level_multi_shot": True,
            "request_mode": kwargs.get("request_mode") or "multi_shot",
            "output_path": str(sequence_path),
            "_sequence_scene_ids": [scene.id for scene in scenes],
            "DURATION_SECONDS": sequence_duration,
            "duration_seconds": sequence_duration,
            "sequence_timeline": [segment.as_dict() for segment in segments],
        })
        last_sequence_event_at = 0.0
        last_sequence_event_state = None
        last_sequence_event_progress = None

        def report_sequence_provider_progress(progress, state, metadata=None):
            nonlocal last_sequence_event_at, last_sequence_event_state, last_sequence_event_progress
            metadata = metadata if isinstance(metadata, dict) else {}
            try:
                numeric_progress = float(progress)
            except (TypeError, ValueError):
                numeric_progress = None
            if numeric_progress is not None and isfinite(numeric_progress):
                numeric_progress = max(0.0, min(100.0, numeric_progress))
                now = time.monotonic()
                state_changed = state != last_sequence_event_state
                progress_changed = (
                    last_sequence_event_progress is None
                    or abs(numeric_progress - last_sequence_event_progress) >= 1.0
                )
                if state_changed or progress_changed or now - last_sequence_event_at >= 1.0:
                    last_sequence_event_at = now
                    last_sequence_event_state = state
                    last_sequence_event_progress = numeric_progress
                    _broadcast_task_event(project_id, {
                        "type": "progress_update",
                        "project_id": project_id,
                        "task_id": str(task_id),
                        "status": "running",
                        "progress": numeric_progress / 100.0,
                        "current_step": f"provider_{state}",
                        "provider_progress": numeric_progress,
                        "provider_stage": f"provider_{state}",
                        "provider_task_id": metadata.get("provider_task_id"),
                        "provider_status": metadata.get("provider_status") or metadata.get("provider_task_status"),
                        "provider_error": metadata.get("provider_error"),
                    })
            self.update_state(
                state="PROGRESS",
                meta={
                    "current": progress,
                    "total": 100,
                    "step": f"provider_{state}",
                    "provider_task_id": metadata.get("provider_task_id"),
                    "provider_request_submitted": metadata.get("provider_request_submitted"),
                    "provider_status": metadata.get("provider_status") or metadata.get("provider_task_status"),
                    "provider_error": metadata.get("provider_error"),
                },
            )
        provider_kwargs["PROVIDER_PROGRESS_CALLBACK"] = report_sequence_provider_progress
        self.update_state(state="PROGRESS", meta={"current": 10, "total": 100, "step": "sequence_generation"})
        generated = generate_video_task.run(first_scene.id, project_id, task_id, **provider_kwargs)
        source = Path(generated["video_path"])
        if not source.is_file() or source.stat().st_size <= 0:
            raise ValueError("The provider returned an empty sequence video")

        if not requested_sequence_path and source.resolve() == sequence_path.resolve():
            temporary_source = source
        batch_id = uuid4().hex
        staging_paths = [
            output_path.with_name(
                f".{output_path.stem}.sequence-{task_id}.{batch_id}.part{output_path.suffix}"
            )
            for output_path in output_paths
        ]
        self.update_state(state="PROGRESS", meta={"current": 70, "total": 100, "step": "sequence_splitting"})
        split_sequence_video(source, segments, staging_paths)
        timeline_actual = []
        for scene, staging_path in zip(scenes, staging_paths):
            metrics = video_candidate_metrics(staging_path)
            timeline_actual.append({
                "scene_number": scene.scene_number,
                "duration_seconds": metrics.get("duration_seconds") if isinstance(metrics, dict) else None,
                "status": metrics.get("status") if isinstance(metrics, dict) else "unavailable",
                "temporal_sample_evidence": (
                    metrics.get("temporal_sample_evidence") if isinstance(metrics, dict) else None
                ),
                "sampled_frames": metrics.get("sampled_frames") if isinstance(metrics, dict) else None,
            })
        timeline_report = SequenceTimelineAuditService().audit(
            [segment.as_dict() for segment in segments], timeline_actual
        ).to_dict()
        timeline_report.update({"kind": "sequence_timeline_audit", "sequence_task_id": task_id})
        from src.utils.storage import storage_manager
        timeline_report_path = (
            storage_manager.get_project_path(project_id)
            / "reviews"
            / f"sequence_timeline_{task_id}.json"
        )
        write_report(timeline_report_path, timeline_report)
        if timeline_report.get("status") != "passed":
            raise ReviewError(
                "Sequence timeline contract failed: "
                + "; ".join(item.get("message", item.get("code", "unknown")) for item in timeline_report.get("issues", []))
            )
        sequence_provider_metadata = {}
        provider_metadata_path = _provider_metadata_path(source)
        if provider_metadata_path.is_file():
            try:
                loaded = json.loads(provider_metadata_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    sequence_provider_metadata = loaded
            except (OSError, ValueError):
                logger.warning("Could not read sequence provider metadata: {}", provider_metadata_path)
        boundary_report = video_boundary_continuity([str(path) for path in staging_paths])
        boundary_report = {
            "kind": "sequence_boundary_continuity",
            "sequence_task_id": task_id,
            **boundary_report,
        }
        boundary_report_path = (
            storage_manager.get_project_path(project_id)
            / "reviews"
            / f"sequence_boundary_{task_id}.json"
        )
        write_report(boundary_report_path, boundary_report)
        _validate_sequence_boundary_report(boundary_report, boundary_report_path)
        sequence_manifest.update({
            "provider_metadata_path": str(provider_metadata_path) if provider_metadata_path.is_file() else None,
            "timeline_report_path": str(timeline_report_path),
            "boundary_report_path": str(boundary_report_path),
        })
        for scene, staging_path, output_path, segment in zip(scenes, staging_paths, output_paths, segments):
            segment_report = _sequence_segment_quality_report(
                scene, str(staging_path), project_id, db, sequence_provider_metadata,
                expected_duration_seconds=getattr(segment, "duration_seconds", None),
            )
            if segment_report.get("status") != "passed":
                raise ReviewError(
                    f"Sequence segment scene {scene.scene_number} is not production-ready: "
                    f"{segment_report.get('error') or 'quality review failed'}"
                )
            # Stage provider provenance and the continuity anchor before any
            # segment becomes visible. The sidecars point to final paths,
            # while their source hash is computed from the staged media.
            derived_metadata = segment_report.get("selected_provider_metadata") or {}
            _write_provider_metadata(staging_path, derived_metadata)
            last_frame_path = _extract_video_last_frame(staging_path)
            if last_frame_path:
                _write_json_sidecar(
                    _continuity_metadata_path(staging_path),
                    {
                        "last_frame_url": (
                            derived_metadata.get("last_frame_url")
                            if isinstance(derived_metadata.get("last_frame_url"), str)
                            else None
                        ),
                        "last_frame_path": str(
                            output_path.with_name(f"{output_path.stem}.last_frame.png")
                        ),
                        "source": derived_metadata.get("endpoint"),
                        "source_video_sha256": file_hash(staging_path),
                    },
                )
        def commit_sequence():
            for scene, output_path in zip(scenes, output_paths):
                scene.video_path = str(output_path)
            _write_sequence_manifest(sequence_path, {
                **sequence_manifest,
                "status": "completed",
                "published_video_paths": [str(path) for path in output_paths],
            })
            db.commit()

        _publish_sequence_artifacts_atomically(staging_paths, output_paths, finalize=commit_sequence)
        try:
            self.update_state(state="PROGRESS", meta={"current": 100, "total": 100, "step": "sequence_completed"})
        except Exception as exc:
            logger.warning("Sequence {} is published but its final progress update failed: {}", task_id, exc)
        return {
            "project_id": project_id,
            "scene_ids": scene_ids,
            "video_paths": [str(path) for path in output_paths],
            "segments": [segment.as_dict() for segment in segments],
            "sequence_evidence": {
                "boundary_status": boundary_report.get("status"),
                "severe_transition_count": int(boundary_report.get("severe_transition_count") or 0),
                "geometry_mismatch_count": int(boundary_report.get("geometry_mismatch_count") or 0),
                "fps_mismatch_count": int(boundary_report.get("fps_mismatch_count") or 0),
                "pixel_format_mismatch_count": int(boundary_report.get("pixel_format_mismatch_count") or 0),
                "segment_count": len(segments),
                "report_path": str(boundary_report_path),
                "timeline_report_path": str(timeline_report_path),
            },
            "status": "completed",
        }
    except Exception as exc:
        if sequence_manifest is not None and sequence_path is not None:
            sequence_manifest.update({"status": "failed", "error_type": type(exc).__name__})
            try:
                _write_sequence_manifest(sequence_path, sequence_manifest)
            except OSError:
                logger.warning("Could not persist failed sequence manifest for {}", sequence_path)
        db.rollback()
        raise
    finally:
        # A prefix glob for sequence_42 would also remove sequence_420 and
        # unrelated renders. Only clean this invocation's exact staging paths.
        cleanup = [item for path in staging_paths for item in (
            path, *(path.with_suffix(suffix) for suffix in _VIDEO_SIDECARS)
        )]
        if temporary_source is not None:
            cleanup.extend([temporary_source, temporary_source.with_suffix(".last_frame.png"),
                            _continuity_metadata_path(temporary_source)])
        for artifact in cleanup:
            remove_temporary_file(artifact)
        db.close()
