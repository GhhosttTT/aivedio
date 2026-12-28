"""Project-level production readiness checks for short-drama generation."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import time
from concurrent.futures import Future
from threading import Lock
from dataclasses import dataclass
from pathlib import Path

import httpx
from sqlalchemy.orm import Session

from src.config import settings
from src.database.models import Character, Project, Scene
from src.services.character_service import get_character_manager
from src.services.character_identity_service import CharacterIdentityService, FACIAL_FIELDS, load_identity_spec
from src.services.character_turnaround_album import CharacterTurnaroundAlbumService
from src.services.content_safety_audit import ContentSafetyAuditService
from src.services.continuity_asset_pack import ContinuityAssetPackService
from src.services.script_generator import MIN_PRODUCTION_SCENES
from src.services.shot_complexity_service import ShotComplexityService
from src.services.shot_state_continuity import ShotStateContinuityService
from src.services.spatial_control_assets import SpatialControlAssetService
from src.services.visual_style_assets import VisualStyleAssetService
from src.services.generation_quality_scorecard import (
    MIN_COMMERCIAL_PRODUCTION_SCORE,
    build_generation_quality_scorecard,
    production_score_meets_candidate_threshold,
)
from src.services.generation_review import file_hash, invalidate_quality_reports_without_current_media
from src.services.local_omni_provider import SHORT_EDGES, omni_configuration_fingerprint
from src.services.production_workflow_profile import ProductionWorkflowProfileService, REQUIRED_IMAGE_PIPELINE_STAGES
from src.services.quality_loop import build_quality_loop_plan
from src.services.story_room_quality import StoryRoomQualityService
from src.services.topic_brief import TopicBriefService
from src.services.rhythm_audit import RhythmAuditService
from src.services.video_director_service import VideoDirectorService
from src.services.local_video_engine_router import resolve_local_video_engine_route
from src.services import controlled_video_review, ltx_union, motion_tracks, union_reference
from src.services.video_engine_preflight import (
    local_video_configuration_fingerprint,
    preflight_production_video_engine,
)
from src.utils.storage import storage_manager, is_diagnostic_media


_READY_REPORT_TTL_SECONDS = 10.0
_READY_REPORT_CACHE_MAX_ENTRIES = 64
_READY_REPORT_CACHE: dict[tuple, tuple[float, dict]] = {}


_READY_REPORT_LOCK = Lock()
_READY_IN_FLIGHT: dict[tuple, Future] = {}


def clear_production_readiness_cache(project_id: int | None = None) -> None:
    with _READY_REPORT_LOCK:
        if project_id is not None:
            for cache in (_READY_REPORT_CACHE, _READY_IN_FLIGHT):
                for key in list(cache):
                    if key[0] == project_id:
                        del cache[key]
            return
        _READY_REPORT_CACHE.clear()
        # Existing waiters still receive their reply. A later request starts a
        # fresh probe and the detached producer cannot refill the cache.
        _READY_IN_FLIGHT.clear()


def get_cached_production_readiness(
    db_session: Session,
    project_id: int,
    *,
    project_version: str = "",
    include_engine_preflight: bool = True,
    provider_override: str | None = None,
    model_override: str | None = None,
    request_mode_override: str | None = None,
    resolution_override: str | None = None,
    output_format_override: str | None = None,
    duration_override: float | None = None,
) -> dict:
    """Return a readiness report, briefly reusing an unchanged ready result.

    Only ``ready`` reports are cached: blocked projects keep recomputing so a
    fix is reflected immediately, and task creation calls ``build_report``
    directly instead of this helper. The project version and TTL bound how long
    a previously ready report can be served.
    """
    key = (
        project_id,
        project_version,
        bool(include_engine_preflight),
        provider_override or "",
        model_override or "",
        request_mode_override or "",
        resolution_override or "",
        output_format_override or "",
        duration_override,
    )
    with _READY_REPORT_LOCK:
        cached = _READY_REPORT_CACHE.get(key)
        if cached is not None and time.monotonic() - cached[0] < _READY_REPORT_TTL_SECONDS:
            return copy.deepcopy(cached[1])
        future = _READY_IN_FLIGHT.get(key)
        owner = future is None
        if owner:
            future = _READY_IN_FLIGHT[key] = Future()
    if not owner:
        return copy.deepcopy(future.result())

    try:
        report = ProductionReadinessService(db_session).build_report(
            project_id,
            include_engine_preflight=include_engine_preflight,
            provider_override=provider_override,
            model_override=model_override,
            request_mode_override=request_mode_override,
            resolution_override=resolution_override,
            output_format_override=output_format_override,
            duration_override=duration_override,
        )
        snapshot = copy.deepcopy(report)
        with _READY_REPORT_LOCK:
            if _READY_IN_FLIGHT.get(key) is future and report.get("status") == "ready":
                if len(_READY_REPORT_CACHE) >= _READY_REPORT_CACHE_MAX_ENTRIES:
                    _READY_REPORT_CACHE.pop(next(iter(_READY_REPORT_CACHE)))
                _READY_REPORT_CACHE[key] = (time.monotonic(), snapshot)
        future.set_result(snapshot)
        return report
    except BaseException as exc:
        future.set_exception(exc)
        raise
    finally:
        with _READY_REPORT_LOCK:
            if _READY_IN_FLIGHT.get(key) is future:
                del _READY_IN_FLIGHT[key]


@dataclass
class ReadinessIssue:
    code: str
    message: str
    severity: str = "blocker"

    def to_dict(self) -> dict:
        return {"code": self.code, "severity": self.severity, "message": self.message}


class ProductionReadinessService:
    """Build a single evidence report before expensive generation starts."""

    READINESS_REPAIR_ACTIONS = {
        "missing_spatial_asset_pack": ("refreeze_spatial_plan", "spatial", "setup_required"),
        "stale_spatial_asset_pack": ("refreeze_spatial_plan", "spatial", "setup_required"),
        "workflow_profile_not_ready": ("fix_workflow_profile", "workflow", "setup_required"),
        "video_engine_not_ready": ("fix_workflow_profile", "workflow", "setup_required"),
        "reviewer_not_configured": ("start_local_reviewer", "review", "setup_required"),
        "review_backend_not_llama_cpp": ("start_local_reviewer", "review", "setup_required"),
        "missing_character_turnaround_album": ("regenerate_turnaround_album", "character", "setup_required"),
        "missing_character_asset_pack": ("regenerate_character_identity", "character", "setup_required"),
        "missing_character_voice_profile": ("freeze_character_voice_identity", "character", "manual"),
        "missing_character_references": ("regenerate_character_identity", "character", "setup_required"),
        "topic_brief_incomplete": ("complete_topic_brief", "story", "manual"),
        "topic_brief_low_specificity": ("refine_topic_brief", "story", "manual"),
        "market_evidence_missing": ("complete_market_evidence", "story", "manual"),
        "market_evidence_low_confidence": ("complete_market_evidence", "story", "manual"),
        "content_safety_review_required": ("review_content_safety", "compliance", "manual"),
        "weak_story_rhythm": ("rewrite_short_drama_story_rhythm", "script", "setup_required"),
        "weak_story_room_quality": ("rewrite_short_drama_story_rhythm", "script", "setup_required"),
        "story_room_not_approved": ("approve_story_room", "script", "manual"),
        "stale_story_room_approval": ("approve_story_room", "script", "manual"),
        "episode_rhythm_warning": ("rewrite_short_drama_story_rhythm", "script", "setup_required"),
        "complex_shot_warnings": ("split_scene", "script", "manual"),
        "invalid_shot_execution_contract": ("compile_shot_execution_contracts", "script", "setup_required"),
        "weak_spatial_continuity": ("refreeze_spatial_plan", "spatial", "setup_required"),
        "shot_state_continuity_conflicts": ("review_shot_state_continuity", "script", "manual"),
        "missing_continuity_asset_pack": ("freeze_continuity_assets", "continuity", "setup_required"),
        "stale_continuity_asset_pack": ("freeze_continuity_assets", "continuity", "setup_required"),
        "missing_sample_validation": ("run_real_gpu_sample_validation", "validation", "manual"),
        "sample_validation_not_production_ready": ("run_real_gpu_sample_validation", "validation", "manual"),
        "sample_validation_video_temporal_gate_not_passed": (
            "lower_motion_and_regenerate_video", "video", "auto",
        ),
        "sample_validation_video_identity_gate_not_passed": (
            "regenerate_video_with_performance_direction", "video", "auto",
        ),
        "sample_validation_video_performance_gate_not_passed": (
            "regenerate_video_with_performance_direction", "video", "auto",
        ),
        "sample_validation_video_aesthetic_gate_not_passed": (
            "refine_video_commercial_aesthetic", "video", "auto",
        ),
        "sample_validation_video_platform_reference_gate_not_passed": (
            "refine_video_commercial_aesthetic", "video", "auto",
        ),
        "sample_validation_repair_queue_not_empty": (
            "manual_review", "review", "manual",
        ),
    }

    def __init__(self, db_session: Session):
        self.db = db_session

    def build_report(
        self,
        project_id: int,
        include_engine_preflight: bool = True,
        provider_override: str | None = None,
        model_override: str | None = None,
        request_mode_override: str | None = None,
        resolution_override: str | None = None,
        output_format_override: str | None = None,
        duration_override: float | None = None,
    ) -> dict:
        project = self.db.query(Project).filter(Project.id == project_id).first()
        if not project:
            return {
                "project_id": project_id,
                "status": "blocked",
                "blockers": [
                    ReadinessIssue("project_missing", f"Project does not exist: {project_id}").to_dict()
                ],
                "warnings": [],
                "checks": {},
                "action_items": [f"Create or restore project {project_id} before production."],
            }

        scenes = (
            self.db.query(Scene)
            .filter(Scene.project_id == project_id)
            .order_by(Scene.scene_number)
            .all()
        )
        characters = self.db.query(Character).filter(Character.project_id == project_id).all()
        provider = str(provider_override or os.getenv("GENERATION_PROVIDER") or settings.GENERATION_PROVIDER).strip().lower()
        blockers: list[ReadinessIssue] = []
        warnings: list[ReadinessIssue] = []
        checks = {
            "script": self._script_check(project, scenes, blockers),
            "story_rhythm": self._story_rhythm_check(project, scenes, blockers, warnings),
            "story_room": self._story_room_check(project, scenes, blockers, warnings),
            "episode_rhythm": self._episode_rhythm_check(
                project, scenes, blockers, warnings, provider, duration_override,
            ),
            "topic_brief": self._topic_brief_check(project, warnings),
            "content_safety": self._content_safety_check(project, scenes, blockers),
            "visual_format": self._visual_format_check(blockers),
            "draft_media_fallback": self._draft_media_fallback_check(blockers),
            "image_postprocess": self._image_postprocess_check(blockers, probe_live=include_engine_preflight),
            "video_postprocess": self._video_postprocess_check(blockers),
            "characters": self._character_check(project, scenes, characters, blockers, warnings),
            "shot_complexity": self._shot_complexity_check(project, scenes, blockers, warnings),
            "shot_state_continuity": self._shot_state_continuity_check(project, warnings),
            "continuity_assets": self._continuity_asset_check(project, scenes, blockers),
            "spatial_continuity": self._spatial_continuity_check(project, scenes, characters, blockers, warnings),
            "visual_style": self._visual_style_check(project, scenes, blockers),
            "workflow_profile": self._workflow_profile_check(blockers, provider),
            "regional_identity": self._regional_identity_check(project, scenes, blockers),
            "reviewer": self._reviewer_check(blockers, probe_live=include_engine_preflight),
            "project_generation_quality": self._project_generation_quality_check(project, warnings),
        }
        tracked = [item for item in self._script_scene_map(project).values() if ltx_union.independent_shot(item)]
        if tracked:
            if str(request_mode_override or "").lower() in {"multi_shot", "seedance_2_5", "2.5"}:
                blockers.append(ReadinessIssue("motion_track_sequence", "运动轨迹和参考视频控制镜头不支持合并生成"))
            checks["motion_tracks"] = self._motion_track_check(
                tracked, scenes, provider, duration_override, blockers,
            )
        sample_warning_start = len(warnings)
        checks["sample_validation"] = self._sample_validation_check(
            warnings, provider, resolution_override, request_mode_override,
        )
        if len(warnings) > sample_warning_start:
            blockers.append(ReadinessIssue(
                "sample_validation_not_production_ready",
                "Resolve all real GPU sample-validation and human-review findings before final production.",
            ))
        if include_engine_preflight:
            checks["video_engine"] = self._video_engine_check(
                blockers,
                provider_override,
                model_override,
                request_mode_override,
                resolution_override,
                output_format_override,
                duration_override,
            )

        action_items = [issue.message for issue in blockers + warnings]
        repair_actions = self._readiness_repair_actions([*blockers, *warnings])
        if provider == "local_omni":
            for action in repair_actions:
                if action["action"] == "run_real_gpu_sample_validation":
                    action["instructions"] = (
                        "按 docs/local-omni.md 完成分镜图验收，使用 render-omni-sample 生成样片，"
                        "再对同一文件执行 compare-baseline、人工复核、summarize 和 acceptance-package。"
                    )
        status = "blocked" if blockers else ("needs_review" if warnings else "ready")
        return {
            "project_id": project_id,
            "status": status,
            "blockers": [issue.to_dict() for issue in blockers],
            "warnings": [issue.to_dict() for issue in warnings],
            "checks": checks,
            "action_items": action_items,
            "repair_actions": repair_actions,
        }

    def _content_safety_check(
        self,
        project: Project,
        scenes: list[Scene],
        blockers: list[ReadinessIssue],
    ) -> dict:
        report = ContentSafetyAuditService().audit(project, scenes)
        from src.services.human_review import HumanReviewStore

        decision = HumanReviewStore(project.id).active("content_safety", report)
        if decision:
            report["human_decision"] = decision
        if decision and decision.get("decision") == "approved":
            report["audit_status"] = report.get("status")
            report["status"] = "passed"
            report["message"] = "Content-safety evidence was explicitly approved by a human reviewer."
        if report.get("status") != "passed":
            blockers.append(ReadinessIssue(
                "content_safety_review_required",
                report.get("message") or "Complete content-safety review before production.",
            ))
        return report

    def _readiness_repair_actions(self, blockers: list[ReadinessIssue]) -> list[dict]:
        actions = []
        seen = set()
        for issue in blockers:
            action, stage, execution = self.READINESS_REPAIR_ACTIONS.get(
                issue.code,
                ("manual_review", "review", "manual"),
            )
            if action in seen:
                continue
            seen.add(action)
            action_item = {
                "action": action,
                "stage": stage,
                "execution": execution,
                "source_report": "production_readiness",
                "reason": issue.message,
                "severity": issue.severity,
                "recommendation": (
                    f"Resolve production readiness {'blocker' if issue.severity == 'blocker' else 'warning'}: "
                    f"{issue.code}."
                ),
            }
            # Local sample validation is a global capability gate, not
            # project-scoped scene evidence. Keep its suggested automation
            # metadata for reporting, but prevent the UI from pretending it
            # can target a project's unknown scene.
            if issue.code.startswith("sample_validation_"):
                action_item["scope"] = "global_sample"
            if action == "run_real_gpu_sample_validation":
                action_item["instructions"] = (
                    "按 docs/local-generation-3060.md 的验收顺序运行：preflight → render-images → "
                    "review-images → review-video → compare-baseline → summarize → acceptance-package。"
                )
            actions.append(action_item)
        return actions

    def _topic_brief_check(self, project: Project, warnings: list[ReadinessIssue]) -> dict:
        report = TopicBriefService().check(project.id)
        if report["status"] != "ready":
            warnings.append(ReadinessIssue(
                "topic_brief_incomplete",
                "Lock target audience, platform, genre, opening hook, and region before commercial production.",
                severity="warning",
            ))
        elif report.get("score_status") != "passed":
            warnings.append(ReadinessIssue(
                "topic_brief_low_specificity",
                "Improve topic specificity before commercial production: "
                + "; ".join(report.get("recommendations") or ["review the market brief"]),
                severity="warning",
            ))
        market_fit = report.get("market_fit") or {}
        if market_fit.get("status") == "missing":
            warnings.append(ReadinessIssue(
                "market_evidence_missing",
                "Add comparable titles, differentiation, and a measurable success metric before commercial production.",
                severity="warning",
            ))
        elif market_fit.get("status") != "passed":
            warnings.append(ReadinessIssue(
                "market_evidence_low_confidence",
                "Strengthen market evidence: " + "; ".join(market_fit.get("recommendations") or []),
                severity="warning",
            ))
        return report

    def _regional_identity_check(self, project, scenes, blockers) -> dict:
        script_scenes = self._script_scene_map(project)
        required_counts = sorted({
            len(self._visible_character_names(scene, script_scenes.get(scene.scene_number, {})))
            for scene in scenes
        } - {0, 1})
        if not required_counts:
            return {"status": "not_required", "required_character_counts": []}
        path = settings.COMFYUI_MULTI_REFERENCE_WORKFLOW_PATH
        report = {"status": "blocked", "required_character_counts": required_counts, "workflow_path": path}
        try:
            if not path:
                raise ValueError("Configure COMFYUI_MULTI_REFERENCE_WORKFLOW_PATH for multi-character shots")
            from src.models.workflow_config import WorkflowConfig
            config = WorkflowConfig.from_json_file(path)
            slots = config.parameters.default.get("reference_slots")
            if not isinstance(slots, list) or any(count != len(slots) for count in required_counts):
                raise ValueError("Regional reference_slots must cover every visible character; split shots with unsupported cast counts")
            report["reference_slots"] = len(slots)
            report["status"] = "configured"
        except (OSError, ValueError, TypeError) as exc:
            report["error"] = str(exc)
            blockers.append(ReadinessIssue("regional_identity_workflow_missing", str(exc)))
        return report

    def _script_check(self, project: Project, scenes: list[Scene], blockers: list[ReadinessIssue]) -> dict:
        scene_count = len(scenes)
        numbers = [scene.scene_number for scene in scenes]
        expected = list(range(1, scene_count + 1))
        if scene_count == 0:
            blockers.append(ReadinessIssue("no_scenes", "Generate a script and storyboard before production."))
        elif scene_count < MIN_PRODUCTION_SCENES and not settings.GENERATION_ALLOW_SVD_PRODUCTION_FALLBACK:
            blockers.append(ReadinessIssue(
                "too_few_atomic_scenes",
                f"Short-drama production needs at least {MIN_PRODUCTION_SCENES} atomic scenes; current project has {scene_count}.",
            ))
        if numbers != expected:
            blockers.append(ReadinessIssue(
                "non_contiguous_scene_numbers",
                "Scene numbers must be contiguous from 1 before production.",
            ))
        return {
            "scene_count": scene_count,
            "minimum_production_scenes": MIN_PRODUCTION_SCENES,
            "scene_numbers": numbers,
            "contiguous_scene_numbers": numbers == expected,
            "draft_fallback_enabled": settings.GENERATION_ALLOW_SVD_PRODUCTION_FALLBACK,
            "has_script_json": bool(project.script),
        }

    def _visual_format_check(self, blockers: list[ReadinessIssue]) -> dict:
        width = int(settings.GENERATION_WIDTH)
        height = int(settings.GENERATION_HEIGHT)
        ratio = round(width / height, 4) if height else 0
        target_ratio = round(9 / 16, 4)
        is_vertical = height > width
        is_mobile_short_drama = is_vertical and abs(ratio - target_ratio) <= 0.08
        status = "mobile_short_drama" if is_mobile_short_drama else ("vertical_non_9_16" if is_vertical else "not_vertical")
        if status != "mobile_short_drama":
            blockers.append(ReadinessIssue(
                "non_mobile_short_drama_format",
                (
                    "Use a vertical 9:16 generation format such as 768x1344 before claiming "
                    "mobile short-drama production quality."
                ),
            ))
        return {
            "status": status,
            "width": width,
            "height": height,
            "aspect_ratio": f"{width}:{height}",
            "ratio": ratio,
            "target": "9:16 vertical mobile short drama",
            "recommended": {"width": 768, "height": 1344},
        }

    def _draft_media_fallback_check(self, blockers: list[ReadinessIssue]) -> dict:
        enabled = os.getenv("ENABLE_DRAFT_MEDIA_FALLBACK", "false").lower() in {"1", "true", "yes", "on"}
        if enabled:
            blockers.append(ReadinessIssue(
                "draft_media_fallback_enabled",
                "Disable ENABLE_DRAFT_MEDIA_FALLBACK before production so failed local model calls cannot inject draft placeholder media.",
            ))
        return {
            "enabled": enabled,
            "env": "ENABLE_DRAFT_MEDIA_FALLBACK",
        }

    def _image_postprocess_check(self, blockers: list[ReadinessIssue], *, probe_live: bool = False) -> dict:
        command = settings.GENERATION_IMAGE_POSTPROCESS_COMMAND.strip()
        workflow = str(getattr(settings, "COMFYUI_IMAGE_REPAIR_WORKFLOW_PATH", "") or "").strip()
        configured = bool(command)
        digest = ""
        error = ""
        if workflow and not command:
            from src.services.comfyui_service import ComfyUIService, ComfyUIError
            try:
                raw = Path(workflow).read_bytes()
                graph = json.loads(raw)
                nodes = graph.get("nodes", graph) if isinstance(graph, dict) else None
                if not isinstance(nodes, dict) or not nodes:
                    raise ValueError("工作流缺少节点")
                encoded = json.dumps(nodes)
                if not all(key in encoded for key in ("{input_image}", "{repair_target}")):
                    raise ValueError("工作流缺少原图或修复目标")
                if not all(isinstance(node, dict) and isinstance(node.get("inputs"), dict)
                           and node.get("class_type") for node in nodes.values()):
                    raise ValueError("工作流节点格式错误")
                if not any(node["class_type"] == "SaveImage" for node in nodes.values()):
                    raise ValueError("工作流缺少图片输出")
                if probe_live:
                    service = ComfyUIService(timeout=15)
                    try:
                        service.preflight(nodes)
                    finally:
                        service.client.close()
                digest = hashlib.sha256(raw).hexdigest()
                configured = True
            except (OSError, ValueError, KeyError, TypeError, httpx.HTTPError, ComfyUIError) as exc:
                error = f"本地精修工作流校验失败，{exc}"
        required = bool(settings.GENERATION_REQUIRE_IMAGE_POSTPROCESS)
        if not required:
            blockers.append(ReadinessIssue(
                "image_postprocess_not_required",
                (
                    "Enable GENERATION_REQUIRE_IMAGE_POSTPROCESS=true before final production so local face, detail, "
                    "and upscale refinement cannot be skipped."
                ),
            ))
        if not configured:
            blockers.append(ReadinessIssue(
                "image_postprocess_not_configured",
                error or "请配置本地关键帧精修工作流或精修命令。",
            ))
        return {
            "required": required,
            "configured": configured,
            "timeout_seconds": settings.GENERATION_IMAGE_POSTPROCESS_TIMEOUT_SECONDS,
            "command_sha256": hashlib.sha256(command.encode("utf-8")).hexdigest() if command else "",
            "workflow_sha256": digest,
            "backend": "command" if command else "comfyui" if configured else None,
        }

    def _video_postprocess_check(self, blockers: list[ReadinessIssue]) -> dict:
        enabled = bool(settings.GENERATION_VIDEO_POSTPROCESS)
        width = int(settings.GENERATION_WIDTH)
        height = int(settings.GENERATION_HEIGHT)
        fps = int(settings.GENERATION_VIDEO_OUTPUT_FPS)
        if not enabled:
            blockers.append(ReadinessIssue(
                "video_postprocess_disabled",
                (
                    "Enable GENERATION_VIDEO_POSTPROCESS=true so candidate clips and final composition use a "
                    "stable short-drama frame contract before local VLM review and publishing."
                ),
            ))
        return {
            "enabled": enabled,
            "width": width,
            "height": height,
            "fps": fps,
            "frame_contract": "scale_pad_setsar_fps_yuv420p",
            "codec": "libx264",
            "crf": 18,
            "preset": "slow",
            "movflags": "+faststart",
        }

    def _story_rhythm_check(
        self,
        project: Project,
        scenes: list[Scene],
        blockers: list[ReadinessIssue],
        warnings: list[ReadinessIssue],
    ) -> dict:
        if len(scenes) < 4:
            return {
                "status": "insufficient_material",
                "score": 0,
                "summary": "Need at least 4 scenes to inspect short-drama rhythm.",
                "signals": {},
                "missing": ["hook", "escalation", "reversal", "ending_hook"],
            }

        ordered = sorted(scenes, key=lambda scene: scene.scene_number)
        scene_texts = [
            " ".join(filter(None, [scene.visual_description or "", scene.dialogue or ""]))
            for scene in ordered
        ]
        full_text = " ".join(scene_texts)
        early_text = " ".join(scene_texts[:2])
        ending_text = " ".join(scene_texts[-2:])

        hook_terms = [
            "秘密", "背叛", "离婚", "复仇", "重生", "陷害", "真相", "危机", "威胁", "怀孕",
            "betray", "secret", "revenge", "divorce", "truth", "threat", "crisis",
        ]
        conflict_terms = [
            "争吵", "质问", "拒绝", "威胁", "冲突", "崩溃", "揭穿", "逼迫", "哭", "怒",
            "argue", "confront", "refuse", "threaten", "fight", "breakdown", "expose",
        ]
        reversal_terms = [
            "反转", "突然", "没想到", "竟然", "原来", "发现", "揭露", "身份", "证据",
            "suddenly", "reveals", "discovers", "evidence", "identity", "twist",
        ]
        ending_terms = [
            "未完", "待续", "门被推开", "电话响", "真相", "证据", "出现", "转身",
            "cliffhanger", "to be continued", "phone rings", "truth", "evidence", "appears",
        ]

        def count_terms(text: str, terms: list[str]) -> int:
            lowered = text.lower()
            return sum(lowered.count(term.lower()) for term in terms)

        dialogue_scenes = sum(1 for scene in ordered if (scene.dialogue or "").strip())
        hook_score = count_terms(early_text, hook_terms) + len(re.findall(r"[!?！？]", early_text))
        conflict_count = count_terms(full_text, conflict_terms)
        reversal_count = count_terms(full_text, reversal_terms)
        ending_hook_score = count_terms(ending_text, ending_terms) + len(re.findall(r"[!?！？]", ending_text))
        conflict_density = round(conflict_count / max(len(ordered), 1), 3)
        dialogue_density = round(dialogue_scenes / max(len(ordered), 1), 3)

        signals = {
            "early_hook": hook_score > 0,
            "conflict_density": conflict_density,
            "has_reversal": reversal_count > 0,
            "ending_hook": ending_hook_score > 0,
            "dialogue_density": dialogue_density,
        }
        missing = []
        if not signals["early_hook"]:
            missing.append("hook")
        if conflict_density < 0.25:
            missing.append("escalation")
        if not signals["has_reversal"]:
            missing.append("reversal")
        if not signals["ending_hook"]:
            missing.append("ending_hook")
        if dialogue_density < 0.5:
            missing.append("dialogue_drive")

        score = 5 - min(len(missing), 5)
        status = "passed" if score >= 4 else ("warn" if score >= 2 else "weak")
        if status == "weak":
            blockers.append(ReadinessIssue(
                "weak_story_rhythm",
                "Rewrite weak short-drama rhythm before final production: " + ", ".join(missing),
            ))
        elif status == "warn":
            warnings.append(ReadinessIssue(
                "weak_story_rhythm",
                "Improve short-drama rhythm before final production: " + ", ".join(missing),
                severity="warning",
            ))
        return {
            "status": status,
            "score": score,
            "signals": signals,
            "missing": missing,
            "term_hits": {
                "hook": hook_score,
                "conflict": conflict_count,
                "reversal": reversal_count,
                "ending_hook": ending_hook_score,
            },
        }

    def _story_room_check(
        self,
        project: Project,
        scenes: list[Scene],
        blockers: list[ReadinessIssue],
        warnings: list[ReadinessIssue],
    ) -> dict:
        report = StoryRoomQualityService().evaluate(project, scenes, self._script_scene_map(project)).to_dict()
        if report["status"] != "passed":
            blockers.append(ReadinessIssue(
                "weak_story_room_quality",
                "Rewrite story-room quality before final production: " + ", ".join(report["missing"]),
            ))
        else:
            service = StoryRoomQualityService()
            approval = service.load_approval(project.id)
            expected_hash = service.input_signature(project, scenes)
            approval_status = "missing"
            if isinstance(approval, dict) and approval.get("input_hash") == expected_hash:
                approval_status = "approved"
            elif isinstance(approval, dict):
                approval_status = "stale"
            report["approval"] = {
                "status": approval_status,
                "input_hash": expected_hash,
                "approved_hash": approval.get("input_hash") if isinstance(approval, dict) else None,
            }
            if approval_status == "missing":
                blockers.append(ReadinessIssue(
                    "story_room_not_approved",
                    "Approve the passing story-room report before final production.",
                ))
            elif approval_status == "stale":
                blockers.append(ReadinessIssue(
                    "stale_story_room_approval",
                    "Story or scene decisions changed after story-room approval; review and approve again.",
                ))
        return report

    def _motion_track_check(self, items, scenes, provider, duration_override, blockers):
        director = VideoDirectorService(provider=provider, duration_override=duration_override)
        by_number = {scene.scene_number: scene for scene in scenes}
        routes = {}
        for item in items:
            number = item["scene_number"]
            scene = by_number.get(number)
            try:
                if provider != "local_comfyui" or scene is None:
                    raise ValueError("运动控制需要 local_comfyui 和已保存的镜头")
                motion_tracks.require_scene_opening(scene)
                names = self._visible_character_names(scene, item)
                plan = director.plan_scene(scene, visible_characters=[{"name": name} for name in names])
                if ltx_union.mode(item):
                    if ltx_union.mode(plan.as_dict()) != ltx_union.mode(item):
                        raise ValueError("镜头计划缺少指定的 Union Control 模式")
                    union_reference.require_project_source(scene.project_id, plan.motion_reference_video)
                    union_reference.inspect_source(plan.motion_reference_video, plan.target_duration_seconds, plan.fps)
                elif not motion_tracks.plan_tracks(plan.as_dict()):
                    raise ValueError("镜头计划缺少剧本中指定的运动轨迹")
                route = resolve_local_video_engine_route(
                    settings.COMFYUI_VIDEO_ENGINE_REGISTRY_PATH, shot_plan=plan.as_dict(),
                    has_temporal_keyframes=False, available_vram_gb=float(settings.LOCAL_VIDEO_VRAM_BUDGET_GB),
                )
                if not route:
                    raise ValueError("请在 COMFYUI_VIDEO_ENGINE_REGISTRY_PATH 注册对应的 LTX-2.5 运动控制引擎")
                motion_tracks.require_track_canvas(settings.GENERATION_WIDTH, settings.GENERATION_HEIGHT)
                routes[number] = route.engine_id
            except ValueError as exc:
                blockers.append(ReadinessIssue("motion_track_unavailable", f"镜头 {number} 运动控制不可用，{exc}"))
        return {"status": "ready" if len(routes) == len(items) else "blocked", "routes": routes}

    def _episode_rhythm_check(
        self,
        project: Project,
        scenes: list[Scene],
        blockers: list[ReadinessIssue],
        warnings: list[ReadinessIssue],
        provider: str | None = None,
        duration_override: float | None = None,
    ) -> dict:
        try:
            report = RhythmAuditService(
                provider=provider, duration_override=duration_override,
            ).audit(project, scenes).to_dict()
        except ValueError as exc:
            blockers.append(ReadinessIssue("episode_rhythm_conflict", str(exc)))
            return {"status": "needs_review", "message": str(exc), "timeline": [], "issues": []}
        if report["status"] == "needs_review":
            blockers.append(ReadinessIssue(
                "episode_rhythm_conflict",
                "Resolve hard episode rhythm and dialogue timing conflicts before GPU production.",
            ))
        elif report["status"] == "warn":
            warnings.append(ReadinessIssue(
                "episode_rhythm_warning",
                "Review episode rhythm warnings before final production.",
                severity="warning",
            ))
        return report

    def _character_check(
        self,
        project: Project,
        scenes: list[Scene],
        characters: list[Character],
        blockers: list[ReadinessIssue],
        warnings: list[ReadinessIssue],
    ) -> dict:
        by_name = {character.name: character for character in characters}
        script_scenes = self._script_scene_map(project)
        visible_names: list[str] = []
        scene_payload = []
        for scene in scenes:
            names = self._visible_character_names(scene, script_scenes.get(scene.scene_number, {}))
            visible_names.extend(names)
            scene_payload.append({"scene_number": scene.scene_number, "visible_characters": names})
        required_names = sorted(set(visible_names))
        missing_records = [name for name in required_names if name not in by_name]
        if missing_records:
            blockers.append(ReadinessIssue(
                "missing_character_records",
                "Create character records for visible roles: " + ", ".join(missing_records),
            ))

        manager = get_character_manager()
        character_payload = []
        identity_specs = []
        missing_identity_specs = []
        incomplete_identity_specs = []
        missing_references = []
        missing_appearance = []
        missing_asset_packs = []
        stale_asset_packs = []
        missing_turnaround_albums = []
        stale_turnaround_albums = []
        missing_voice_profiles = []
        album_service = CharacterTurnaroundAlbumService()
        for name in required_names:
            character = by_name.get(name)
            if not character:
                continue
            identity_spec = load_identity_spec(character.visual_description)
            missing_fields = self._missing_identity_fields(identity_spec)
            if not identity_spec:
                missing_identity_specs.append(name)
            elif missing_fields:
                incomplete_identity_specs.append({"name": name, "missing_fields": missing_fields})
            else:
                identity_specs.append(identity_spec)
            references = manager.get_character_references(character.id, project.id)
            if not references:
                missing_references.append(name)
            asset_pack = manager.validate_character_asset_pack(
                character.id,
                project.id,
                identity_spec or {},
                personality=character.personality,
            )
            if asset_pack.get("status") == "missing":
                missing_asset_packs.append(name)
            elif asset_pack.get("status") != "valid":
                stale_asset_packs.append({"name": name, "status": asset_pack.get("status"), "stale": asset_pack.get("stale", [])})
            turnaround_album = album_service.validate_album(character)
            if turnaround_album.get("status") == "missing":
                missing_turnaround_albums.append({"name": name, "missing": turnaround_album.get("missing", [])})
            elif turnaround_album.get("status") != "valid":
                stale_turnaround_albums.append({
                    "name": name,
                    "status": turnaround_album.get("status"),
                    "missing": turnaround_album.get("missing", []),
                    "stale": turnaround_album.get("stale", []),
                })
            if not (character.appearance or "").strip():
                missing_appearance.append(name)
            manifest = asset_pack.get("manifest") if isinstance(asset_pack, dict) else {}
            voice_profile = manifest.get("voice_profile") if isinstance(manifest, dict) else {}
            binding = self._voice_binding(name, voice_profile)
            if binding == "invalid":
                blockers.append(ReadinessIssue(
                    "invalid_character_voice_profile",
                    f"角色 {name} 的声线配置无效，请检查冻结的音色、同名映射冲突和当前配音服务支持的声音。",
                ))
            if binding == "missing":
                missing_voice_profiles.append(name)
            character_payload.append({
                "id": character.id,
                "name": character.name,
                "has_appearance": bool((character.appearance or "").strip()),
                "has_identity_spec": bool(identity_spec),
                "missing_identity_fields": missing_fields,
                "reference_count": len(references),
                "asset_pack_status": asset_pack.get("status"),
                "turnaround_album_status": turnaround_album.get("status"),
                "turnaround_verified_views": turnaround_album.get("verified_views", []),
                "turnaround_missing_views": turnaround_album.get("missing", []),
                "voice_binding": binding,
            })
        if missing_identity_specs:
            blockers.append(ReadinessIssue(
                "missing_character_identity_bible",
                "Generate a structured identity bible for visible characters: " + ", ".join(missing_identity_specs),
            ))
        if incomplete_identity_specs:
            details = "; ".join(
                f"{item['name']} missing {', '.join(item['missing_fields'])}"
                for item in incomplete_identity_specs
            )
            blockers.append(ReadinessIssue(
                "incomplete_character_identity_bible",
                "Complete character identity bible fields: " + details,
            ))
        if missing_references:
            blockers.append(ReadinessIssue(
                "missing_character_references",
                "Approve at least one reference image for visible characters: " + ", ".join(missing_references),
            ))
        if missing_asset_packs:
            blockers.append(ReadinessIssue(
                "missing_character_asset_pack",
                "Freeze character asset packs before production: " + ", ".join(missing_asset_packs),
            ))
        if stale_asset_packs:
            details = "; ".join(
                f"{item['name']} status={item['status']} stale={','.join(item['stale']) or 'unknown'}"
                for item in stale_asset_packs
            )
            blockers.append(ReadinessIssue(
                "stale_character_asset_pack",
                "Re-freeze changed character asset packs before production: " + details,
            ))
        if missing_turnaround_albums:
            blockers.append(ReadinessIssue(
                "missing_character_turnaround_album",
                "Freeze production character turnaround albums before production: "
                + "; ".join(f"{item['name']} missing {', '.join(item['missing'])}" for item in missing_turnaround_albums),
            ))
        if stale_turnaround_albums:
            details = "; ".join(
                f"{item['name']} missing={','.join(item['missing']) or '-'} stale={','.join(item['stale']) or '-'}"
                for item in stale_turnaround_albums
            )
            blockers.append(ReadinessIssue(
                "stale_character_turnaround_album",
                "Re-freeze changed character turnaround albums before production: " + details,
            ))
        if missing_appearance:
            warnings.append(ReadinessIssue(
                "missing_character_appearance",
                "Add detailed face/body/outfit anchors for characters: " + ", ".join(missing_appearance),
                severity="warning",
            ))
        if missing_voice_profiles:
            warnings.append(ReadinessIssue(
                "missing_character_voice_profile",
                "Bind a stable voice ID for dialogue characters before production: " + ", ".join(missing_voice_profiles),
                severity="warning",
            ))
        distinctiveness = CharacterIdentityService().distinctiveness_report(identity_specs)
        if distinctiveness.get("status") == "needs_revision":
            blockers.append(ReadinessIssue(
                "character_identities_too_similar",
                "Revise character identity bibles; at least one visible character pair is too similar.",
            ))
        return {
            "total_characters": len(characters),
            "visible_character_names": required_names,
            "missing_records": missing_records,
            "missing_identity_specs": missing_identity_specs,
            "incomplete_identity_specs": incomplete_identity_specs,
            "missing_references": missing_references,
            "missing_asset_packs": missing_asset_packs,
            "stale_asset_packs": stale_asset_packs,
            "missing_turnaround_albums": missing_turnaround_albums,
            "stale_turnaround_albums": stale_turnaround_albums,
            "missing_appearance": missing_appearance,
            "missing_voice_profiles": missing_voice_profiles,
            "distinctiveness": distinctiveness,
            "characters": character_payload,
            "scenes": scene_payload,
        }

    @staticmethod
    def _voice_binding(name: str, voice_profile: dict | None) -> str:
        from src.services import mimo_tts
        from src.services.tts_service import resolve_speaker_id

        try:
            voice, source = resolve_speaker_id(name, voice_profile)
        except ValueError:
            return "invalid"
        if source not in {"character_asset_pack", "configured_character_voice_map"}:
            return "missing"
        if os.getenv("TTS_PROTOCOL", "").strip() == mimo_tts.PROTOCOL and voice not in mimo_tts.VOICES:
            return "invalid"
        return "asset_pack" if source == "character_asset_pack" else "configured_mapping"

    def _shot_complexity_check(
        self,
        project: Project,
        scenes: list[Scene],
        blockers: list[ReadinessIssue],
        warnings: list[ReadinessIssue],
    ) -> dict:
        script_scenes = self._script_scene_map(project)
        service = ShotComplexityService()
        reports = []
        invalid_contracts = []
        for scene in scenes:
            script_scene = script_scenes.get(scene.scene_number, {})
            visible = self._visible_character_names(scene, script_scene)
            report = service.diagnose(scene.visual_description or "", visible, scene.dialogue or "").to_dict()
            from src.models.shot_specification import ShotSpecification
            from src.services.shot_complexity_service import infer_shot_execution_contract
            raw_spec = script_scene.get("shot_spec") if isinstance(script_scene, dict) else None
            contract_errors = []
            try:
                specification = ShotSpecification.model_validate(raw_spec or {})
                expected = infer_shot_execution_contract(
                    scene.visual_description or "", scene.dialogue or "", visible,
                )
                if not specification.shot_role:
                    contract_errors.append("missing shot_role")
                missing_capabilities = sorted(
                    set(expected["required_engine_capabilities"])
                    - set(specification.required_engine_capabilities)
                )
                if missing_capabilities:
                    contract_errors.append(
                        "missing capabilities " + ", ".join(missing_capabilities)
                    )
            except Exception as exc:
                contract_errors.append(f"invalid shot_spec: {exc}")
            if contract_errors:
                invalid_contracts.append({
                    "scene_number": scene.scene_number,
                    "errors": contract_errors,
                })
            two_character_dialogue = any(
                reason.startswith("two-character dialogue") for reason in report["reasons"]
            )
            effective_status = "needs_split" if two_character_dialogue else report["status"]
            reports.append({
                "scene_number": scene.scene_number,
                "status": effective_status,
                "score": report["score"],
                "reasons": report["reasons"],
                "recommendations": report["recommendations"],
                "suggested_atomic_shots": report.get("suggested_atomic_shots", []),
                "contract_errors": contract_errors,
            })
        needs_split = [item for item in reports if item["status"] == "needs_split"]
        warn = [item for item in reports if item["status"] == "warn"]
        if needs_split:
            scene_numbers = ", ".join(str(item["scene_number"]) for item in needs_split)
            blockers.append(ReadinessIssue(
                "overloaded_shots",
                f"Split overloaded scenes before production: {scene_numbers}.",
            ))
        elif warn:
            scene_numbers = ", ".join(str(item["scene_number"]) for item in warn)
            warnings.append(ReadinessIssue(
                "complex_shot_warnings",
                f"Review complex scenes before final generation: {scene_numbers}.",
                severity="warning",
            ))
        if invalid_contracts:
            details = "; ".join(
                f"scene {item['scene_number']}: {', '.join(item['errors'])}"
                for item in invalid_contracts
            )
            blockers.append(ReadinessIssue(
                "invalid_shot_execution_contract",
                "Complete shot roles and local-engine capability requirements before production: " + details,
            ))
        return {
            "status": (
                "invalid_contract" if invalid_contracts
                else "needs_split" if needs_split
                else "warn" if warn
                else "passed"
            ),
            "summary": {"total": len(reports), "needs_split": len(needs_split), "warn": len(warn)},
            "invalid_contracts": invalid_contracts,
            "scenes": reports,
        }

    def _shot_state_continuity_check(
        self,
        project: Project,
        warnings: list[ReadinessIssue],
    ) -> dict:
        script_scenes = self._script_scene_map(project)
        report = ShotStateContinuityService().assess(script_scenes.values())
        conflicts = [*(report.get("conflicts") or []), *(report.get("asset_conflicts") or [])]
        if conflicts:
            boundaries = ", ".join(
                f"{item['from_scene']}-{item['to_scene']}" for item in conflicts
            )
            warnings.append(ReadinessIssue(
                "shot_state_continuity_conflicts",
                "Review explicit character and asset continuity between shots: " + boundaries + ".",
                severity="warning",
            ))
        return report

    def _continuity_asset_check(
        self,
        project: Project,
        scenes: list[Scene],
        blockers: list[ReadinessIssue],
    ) -> dict:
        report = ContinuityAssetPackService().validate_project_pack(project, scenes)
        current = report.get("current") if isinstance(report.get("current"), dict) else {}
        if not current.get("asset_ids"):
            return {"status": "not_configured", "stale": [], "scene_stale": [], "asset_ids": []}
        if report.get("status") == "missing":
            blockers.append(ReadinessIssue(
                "missing_continuity_asset_pack",
                "Freeze the project continuity asset pack before final production.",
            ))
        elif report.get("status") != "valid":
            blockers.append(ReadinessIssue(
                "stale_continuity_asset_pack",
                "Re-freeze changed continuity assets before final production: "
                + ", ".join(report.get("stale") or [report.get("status", "unknown")]),
            ))
        return {
            "status": report.get("status"),
            "stale": report.get("stale", []),
            "scene_stale": report.get("scene_stale", []),
            "asset_ids": (report.get("manifest") or current).get("asset_ids", []),
        }

    def _spatial_continuity_check(
        self,
        project: Project,
        scenes: list[Scene],
        characters: list[Character],
        blockers: list[ReadinessIssue],
        warnings: list[ReadinessIssue],
    ) -> dict:
        script_scenes = self._script_scene_map(project)
        director = VideoDirectorService(planning_only=True)
        reports = []
        weak = []
        for scene in scenes:
            names = self._visible_character_names(scene, script_scenes.get(scene.scene_number, {}))
            visible = self._visible_character_payload(project.id, names)
            plan = director.plan_scene(scene, project.id, visible).spatial_plan or {}
            missing = [
                field for field in ("shot_scale", "camera_angle", "camera_axis", "character_positions", "continuity_prompt")
                if not plan.get(field)
            ]
            item = {
                "scene_number": scene.scene_number,
                "status": "weak" if missing else "planned",
                "missing_fields": missing,
                "shot_scale": plan.get("shot_scale"),
                "camera_angle": plan.get("camera_angle"),
                "character_positions": plan.get("character_positions") or {},
                "prop_focus": plan.get("prop_focus") or "",
            }
            reports.append(item)
            if missing:
                weak.append(item)
        if weak:
            scene_numbers = ", ".join(str(item["scene_number"]) for item in weak)
            warnings.append(ReadinessIssue(
                "weak_spatial_continuity",
                f"Review spatial continuity plans for scenes: {scene_numbers}.",
                severity="warning",
            ))
        asset_pack = SpatialControlAssetService().validate_project_pack(project, scenes, characters)
        if asset_pack.get("status") == "missing":
            blockers.append(ReadinessIssue(
                "missing_spatial_asset_pack",
                "Freeze the project spatial plan before final production.",
            ))
        elif asset_pack.get("status") != "valid":
            blockers.append(ReadinessIssue(
                "stale_spatial_asset_pack",
                "Re-freeze the project spatial plan before final production: "
                + ", ".join(dict.fromkeys(asset_pack.get("stale") or [asset_pack.get("status", "unknown")])),
            ))
        return {
            "status": "weak" if weak else "planned",
            "summary": {"total": len(reports), "weak": len(weak)},
            "scenes": reports,
            "asset_pack": {
                "status": asset_pack.get("status"),
                "stale": asset_pack.get("stale", []),
                "scene_stale": asset_pack.get("scene_stale", []),
                "control_gaps": asset_pack.get("control_gaps", []),
            },
        }

    def _visual_style_check(
        self,
        project: Project,
        scenes: list[Scene],
        blockers: list[ReadinessIssue],
    ) -> dict:
        report = VisualStyleAssetService().validate_project_style(project, scenes)
        if report.get("status") == "missing":
            blockers.append(ReadinessIssue(
                "missing_visual_style_asset_pack",
                "Freeze the project visual style pack before final production.",
            ))
        elif report.get("status") != "valid":
            blockers.append(ReadinessIssue(
                "stale_visual_style_asset_pack",
                "Re-freeze the project visual style pack before final production: "
                + ", ".join(report.get("stale") or [report.get("status", "unknown")]),
            ))
        return {
            "status": report.get("status"),
            "path": report.get("path"),
            "stale": report.get("stale", []),
            "style_prompt": (report.get("manifest") or report.get("current") or {}).get("style_prompt", ""),
        }

    def _video_engine_check(
        self,
        blockers: list[ReadinessIssue],
        provider_override: str | None = None,
        model_override: str | None = None,
        request_mode_override: str | None = None,
        resolution_override: str | None = None,
        output_format_override: str | None = None,
        duration_override: float | None = None,
    ) -> dict:
        if provider_override or model_override or request_mode_override or resolution_override or output_format_override or duration_override is not None:
            preflight_kwargs = {}
            if provider_override:
                preflight_kwargs["provider_override"] = provider_override
            if model_override:
                preflight_kwargs["model_override"] = model_override
            if request_mode_override:
                preflight_kwargs["request_mode_override"] = request_mode_override
            if resolution_override:
                preflight_kwargs["resolution_override"] = resolution_override
            if output_format_override:
                preflight_kwargs["output_format_override"] = output_format_override
            if duration_override is not None:
                preflight_kwargs["duration_override"] = duration_override
            report = preflight_production_video_engine(**preflight_kwargs)
        else:
            report = preflight_production_video_engine()
        if report.get("status") != "ready_for_production_video_test":
            detail = "; ".join(report.get("action_items") or ["Configure a production video engine."])
            blockers.append(ReadinessIssue("video_engine_not_ready", detail))
        return report

    def _workflow_profile_check(self, blockers: list[ReadinessIssue], provider: str | None = None) -> dict:
        report = ProductionWorkflowProfileService(provider).validate_profile()
        profile = report.get("profile") if isinstance(report.get("profile"), dict) else {}
        covered_stages = profile.get("required_image_pipeline_stages")
        if not isinstance(covered_stages, list):
            covered_stages = []
        report["image_quality_pipeline"] = {
            "required_stages": REQUIRED_IMAGE_PIPELINE_STAGES,
            "covered_stages": covered_stages,
            "missing_stages": [
                stage for stage in REQUIRED_IMAGE_PIPELINE_STAGES
                if stage not in covered_stages
            ],
        }
        video_contract = report.get("video_workflow_contract") if isinstance(report.get("video_workflow_contract"), dict) else {}
        report["video_quality_contract"] = {
            "groups": video_contract.get("groups") or {},
            "missing_groups": video_contract.get("missing_groups") or [],
            "placeholders": video_contract.get("placeholders") or [],
        }
        image_contract = report.get("image_workflow_contract") if isinstance(report.get("image_workflow_contract"), dict) else {}
        report["image_spatial_contract"] = {
            "groups": image_contract.get("groups") or {},
            "missing_groups": image_contract.get("missing_groups") or [],
            "placeholders": image_contract.get("placeholders") or [],
        }
        if report.get("status") != "valid":
            details = []
            if report.get("missing"):
                details.append("missing=" + ",".join(report["missing"]))
            if report.get("stale"):
                details.append("stale=" + ",".join(report["stale"]))
            if report.get("missing_capabilities"):
                details.append("capabilities=" + ",".join(report["missing_capabilities"]))
            missing_video_groups = report["video_quality_contract"]["missing_groups"]
            if missing_video_groups:
                details.append("video_placeholders=" + ",".join(missing_video_groups))
            missing_image_groups = report["image_spatial_contract"]["missing_groups"]
            if missing_image_groups:
                details.append("image_spatial_placeholders=" + ",".join(missing_image_groups))
            blockers.append(ReadinessIssue(
                "workflow_profile_not_ready",
                "Approve a stable production workflow profile for the selected engine before final generation"
                + (": " + "; ".join(details) if details else "."),
            ))
        return report

    def _reviewer_check(self, blockers: list[ReadinessIssue], probe_live: bool = False) -> dict:
        backend = settings.LOCAL_REVIEW_BACKEND.lower().strip()
        configured = backend == "llama_cpp" and bool(settings.LOCAL_REVIEW_BASE_URL and settings.LOCAL_REVIEW_MODEL)
        if backend != "llama_cpp":
            blockers.append(ReadinessIssue(
                "review_backend_not_llama_cpp",
                "Use LOCAL_REVIEW_BACKEND=llama_cpp for the local review path requested for this platform.",
            ))
        if not configured:
            blockers.append(ReadinessIssue(
                "reviewer_not_configured",
                "Configure LOCAL_REVIEW_BASE_URL and LOCAL_REVIEW_MODEL for local VLM review.",
            ))
        if not settings.GENERATION_REQUIRE_IMAGE_REVIEW:
            blockers.append(ReadinessIssue(
                "image_review_not_required",
                "Enable GENERATION_REQUIRE_IMAGE_REVIEW=true before claiming production visual quality.",
            ))
        if not settings.GENERATION_REQUIRE_VIDEO_REVIEW:
            blockers.append(ReadinessIssue(
                "video_review_not_required",
                "Enable GENERATION_REQUIRE_VIDEO_REVIEW=true before claiming production video quality.",
            ))
        probe = self._probe_llama_cpp_reviewer(blockers) if configured and probe_live else {
            "status": "skipped",
            "reason": "live_probe_disabled",
        }
        return {
            "backend": settings.LOCAL_REVIEW_BACKEND,
            "base_url": settings.LOCAL_REVIEW_BASE_URL,
            "model": settings.LOCAL_REVIEW_MODEL,
            "configured": configured,
            "probe": probe,
            "image_review_required": settings.GENERATION_REQUIRE_IMAGE_REVIEW,
            "video_review_required": settings.GENERATION_REQUIRE_VIDEO_REVIEW,
        }

    def _probe_llama_cpp_reviewer(self, blockers: list[ReadinessIssue]) -> dict:
        endpoint = settings.LOCAL_REVIEW_BASE_URL.rstrip("/")
        if not endpoint.endswith("/v1"):
            endpoint += "/v1"
        models_url = endpoint + "/models"
        url = endpoint.removesuffix("/v1") + "/health"
        health = "unconfirmed"
        try:
            with httpx.Client(timeout=settings.LOCAL_REVIEW_PROBE_TIMEOUT, trust_env=False) as client:
                response = client.get(url)
                response.raise_for_status()
                data = response.json()
                state = data.get("status") if isinstance(data, dict) else None
                if state != "ok":
                    retryable = state in ("loading", "no slot available", "busy")
                    blockers.append(ReadinessIssue(
                        "reviewer_probe_failed",
                        "审核服务正在加载或繁忙，请稍后重试预检。" if retryable
                        else "审核服务未返回健康状态，请检查 /health 地址和服务日志。",
                    ))
                    return {
                        "status": "unavailable" if retryable else "invalid_response",
                        "health": health, "endpoint": url, "retryable": retryable,
                    }
                health = "ok"
                url = models_url
                response = client.get(url)
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            retryable = isinstance(exc, httpx.TransportError) or status in (408, 429) or (
                status is not None and status >= 500
            )
            reason = f"HTTP {status}" if status else type(exc).__name__
            if retryable:
                message = f"审核服务暂时无法确认（{reason}），请稍后重试预检。"
            elif health != "ok":
                message = f"审核服务健康状态未确认（{reason}），请检查 /health 地址和访问权限。"
            else:
                message = f"审核服务模型探测失败（{reason}），请核对模型列表和访问权限。"
            blockers.append(ReadinessIssue("reviewer_probe_failed", message))
            return {
                "status": "unavailable",
                "retryable": retryable,
                "health": health,
                "http_status": status,
                "endpoint": url,
                "error": str(exc),
            }
        models = []
        listed = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(listed, list):
            blockers.append(ReadinessIssue("reviewer_probe_failed", "审核服务返回的模型列表格式无效，请检查服务地址。"))
            return {"status": "invalid_response", "endpoint": models_url, "health": health}
        for item in listed:
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip():
                models.append(item["id"])
        if listed and not models:
            blockers.append(ReadinessIssue("reviewer_probe_failed", "模型列表缺少有效的模型标识。"))
            return {"status": "invalid_response", "endpoint": models_url, "health": health}
        model_available = settings.LOCAL_REVIEW_MODEL in models
        if not model_available:
            blockers.append(ReadinessIssue(
                "reviewer_model_not_available",
                (
                    f"llama.cpp reviewer is reachable but LOCAL_REVIEW_MODEL={settings.LOCAL_REVIEW_MODEL} "
                    f"is not listed by {models_url}."
                ),
            ))
        return {
            "status": "available" if model_available else "model_missing",
            "health": health,
            "vision_inference": "not_tested",
            "endpoint": models_url,
            "model_available": model_available,
            "models": models[:20],
        }

    def _sample_validation_check(
        self, warnings: list[ReadinessIssue], provider=None, resolution=None, request_mode=None,
    ) -> dict:
        omni = provider == "local_omni"
        resolution = resolution or "480p"
        path = storage_manager.base_path / "validation" / "validation_summary.json"
        if omni and resolution in SHORT_EDGES:
            dedicated = storage_manager.base_path / "validation-omni" / resolution / path.name
            if dedicated.is_file():
                path = dedicated
        if not path.is_file():
            warnings.append(ReadinessIssue(
                "missing_sample_validation",
                (
                    "Run python -m scripts.validate_local_generation summarize after real GPU samples; "
                    "do not claim short-drama production quality from code tests alone."
                ),
                severity="warning",
            ))
            return {
                "status": "missing",
                "path": str(path),
                "required_status": "ready_for_seed_dance_candidate",
            }
        try:
            summary = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(summary, dict):
                raise ValueError("Expected a validation report object")
        except (OSError, ValueError) as exc:
            warnings.append(ReadinessIssue(
                "invalid_sample_validation",
                f"Fix validation_summary.json before final production: {exc}",
                severity="warning",
            ))
            return {
                "status": "invalid",
                "path": str(path),
                "error": str(exc),
                "required_status": "ready_for_seed_dance_candidate",
            }
        status = summary.get("status")
        checks = summary.get("checks") if isinstance(summary.get("checks"), dict) else {}
        quality_scorecard = summary.get("quality_scorecard") if isinstance(summary.get("quality_scorecard"), dict) else {}
        sample_model = summary.get("local_video_model") if isinstance(summary.get("local_video_model"), dict) else {}
        configured_video_workflow = str(getattr(settings, "COMFYUI_VIDEO_WORKFLOW_PATH", "") or "").strip()
        configured_video_registry = str(
            getattr(settings, "COMFYUI_VIDEO_ENGINE_REGISTRY_PATH", "") or ""
        ).strip()
        local_video_configured = bool(
            configured_video_workflow or configured_video_registry or omni or sample_model.get("provider") == "local_omni"
        )
        if omni:
            current_model = omni_configuration_fingerprint(resolution, request_mode=request_mode or "first_frame")
            coverage = checks.get("local_engine_sample_coverage")
            candidate = path.parent / "omni-shot" / "clip.mp4"
            if not (
                checks.get("video_workflow_ready") is True
                and checks.get("local_engine_sample_coverage_passed") is True
                and isinstance(coverage, dict) and coverage.get("passed") is True
                and coverage.get("passed_engines") == ["local_omni"]
                and candidate.is_file() and coverage.get("candidate_sha256") == file_hash(candidate)
            ):
                warnings.append(ReadinessIssue(
                    "sample_validation_omni_clip_missing",
                    "Validate the LTX clip from render-omni-sample against the baseline and human review.",
                    severity="warning",
                ))
        else:
            current_model = local_video_configuration_fingerprint() if local_video_configured else {}
        if not omni and current_model.get("profile") == "engine_registry":
            coverage = checks.get("local_engine_sample_coverage")
            coverage = coverage if isinstance(coverage, dict) else {}
            for engine in current_model.get("engines", []):
                union = engine.get("model_profile") in ltx_union.PROFILES.values()
                samples = coverage.get("union_samples" if union else "motion_track_samples") or {}
                if not union and engine.get("model_profile") != motion_tracks.PROFILE:
                    continue
                engine_id = engine.get("engine_id")
                sample = samples.get(engine_id) if isinstance(samples, dict) else None
                valid = (
                    coverage.get("passed") is True
                    and engine_id in (coverage.get("passed_engines") or [])
                    and controlled_video_review.sample_current(sample, engine, path.parent)
                )
                if not valid:
                    warnings.append(ReadinessIssue(
                        "sample_validation_union_missing" if union else "sample_validation_motion_track_missing",
                        f"请重新验证 {engine_id} 的运动控制样片并更新验证汇总",
                        severity="warning",
                    ))
        model_binding_present = bool(sample_model.get("fingerprint"))
        model_binding_matches = (
            model_binding_present
            and bool(current_model.get("fingerprint"))
            and sample_model.get("fingerprint") == current_model.get("fingerprint")
            and (not omni or (sample_model == current_model and bool(current_model.get("endpoint_sha256"))))
            and (omni or sample_model.get("provider") != "local_omni")
        )
        if local_video_configured and not model_binding_present:
            warnings.append(ReadinessIssue(
                "sample_validation_model_binding_missing",
                "Rerun preflight-production-video and summarize so the real GPU sample is bound to its local video workflow and native sampling settings.",
                severity="warning",
            ))
        elif local_video_configured and not model_binding_matches:
            warnings.append(ReadinessIssue(
                "sample_validation_model_binding_stale",
                "The current local video workflow or native sampling settings differ from the validated sample. Rerun representative GPU clips and the full validation sequence.",
                severity="warning",
            ))
        if status != "ready_for_seed_dance_candidate":
            warnings.append(ReadinessIssue(
                "sample_validation_not_ready",
                (
                    "Real GPU sample validation has not passed Seed Dance candidate gates; "
                    f"current status is {status or 'unknown'}."
                ),
                severity="warning",
            ))
        if checks.get("render_profile_passed") is not True:
            warnings.append(ReadinessIssue(
                "sample_validation_render_profile_not_production",
                "Rerun local validation samples with production render settings: quality_mode=ultra and optimization_mode=quality.",
                severity="warning",
            ))
        if checks.get("render_workflow_parameters_passed") is not True:
            warnings.append(ReadinessIssue(
                "sample_validation_workflow_parameters_missing",
                "Rerun local validation samples and verify actual ComfyUI workflow parameters are recorded for every rendered case.",
                severity="warning",
            ))
        if checks.get("sample_coverage_passed") is not True:
            sample_coverage = checks.get("sample_coverage") if isinstance(checks.get("sample_coverage"), dict) else {}
            missing = sample_coverage.get("missing")
            missing_note = (
                f" Missing coverage ids: {', '.join(str(item) for item in missing)}."
                if isinstance(missing, list) and missing
                else ""
            )
            warnings.append(ReadinessIssue(
                "sample_validation_coverage_missing",
                (
                    "Expand real GPU validation samples to cover establishing, identity, reaction close-up, "
                    "second-role distinctiveness, prop evidence, and stylized generated-source cases."
                    + missing_note
                ),
                severity="warning",
            ))
        if checks.get("image_review_passed") is not True:
            missing_image_cases = checks.get("image_review_missing_case_ids")
            missing_note = (
                f" Missing image review case ids: {', '.join(missing_image_cases)}."
                if isinstance(missing_image_cases, list) and missing_image_cases
                else ""
            )
            warnings.append(ReadinessIssue(
                "sample_validation_image_review_not_passed",
                (
                    "Run review-images and pass local image VLM platform aesthetic, identity, "
                    f"and turnaround gates for every rendered keyframe.{missing_note}"
                ),
                severity="warning",
            ))
        if checks.get("image_platform_reference_gate_passed") is not True:
            warnings.append(ReadinessIssue(
                "sample_validation_image_platform_reference_gate_not_passed",
                "Improve rendered keyframes until local VLM platform-reference review passes Seed Dance gap, premium casting, mobile frame value, production design, and scroll-stop appeal.",
                severity="warning",
            ))
        if checks.get("video_review_passed") is not True:
            warnings.append(ReadinessIssue(
                "sample_validation_video_review_not_passed",
                "Run review-video and pass local VLM video identity, temporal, platform, and aesthetic gates.",
                severity="warning",
            ))
        if checks.get("video_identity_gate_passed") is not True:
            warnings.append(ReadinessIssue(
                "sample_validation_video_identity_gate_not_passed",
                "Fix face drift, same-face casting, or identity inconsistency in generated clips.",
                severity="warning",
            ))
        if checks.get("video_temporal_gate_passed") is not True:
            warnings.append(ReadinessIssue(
                "sample_validation_video_temporal_gate_not_passed",
                "Fix flicker, warping, broken motion, or unstable character positions in generated clips.",
                severity="warning",
            ))
        if checks.get("video_aesthetic_gate_passed") is not True:
            warnings.append(ReadinessIssue(
                "sample_validation_video_aesthetic_gate_not_passed",
                "Improve generated clip lighting, skin texture, phone readability, polish, and repair-artifact quality.",
                severity="warning",
            ))
        if checks.get("video_platform_reference_gate_passed") is not True:
            warnings.append(ReadinessIssue(
                "sample_validation_video_platform_reference_gate_not_passed",
                "Improve the clip until local VLM platform-reference review passes Seed Dance gap, premium casting, mobile frame value, production design, and scroll-stop appeal.",
                severity="warning",
            ))
        if checks.get("video_character_distinctiveness_gate_passed") is False:
            warnings.append(ReadinessIssue(
                "sample_validation_video_character_distinctiveness_gate_not_passed",
                "Fix same-face casting, copied facial geometry, unclear role readability, or merged visual identity between different characters.",
                severity="warning",
            ))
        if checks.get("video_performance_gate_passed") is not True:
            warnings.append(ReadinessIssue(
                "sample_validation_video_performance_gate_not_passed",
                "Improve generated clip acting, readable emotion, gaze intent, dialogue reaction, body language, and action intent.",
                severity="warning",
            ))
        if checks.get("baseline_contact_sheet_present") is not True:
            warnings.append(ReadinessIssue(
                "sample_validation_baseline_contact_sheet_missing",
                "Rerun compare-baseline with an output path so a Seed Dance contact sheet is available for visual review.",
                severity="warning",
            ))
        if checks.get("baseline_comparison_passed") is not True:
            warnings.append(ReadinessIssue(
                "sample_validation_baseline_comparison_not_passed",
                "Improve the generated clip until Seed Dance baseline comparison passes measurable gates.",
                severity="warning",
            ))
        if checks.get("manual_review_covers_rendered_cases") is not True:
            missing_manual_cases = checks.get("manual_review_missing_case_ids")
            missing_note = (
                f" Missing manual review case ids: {', '.join(missing_manual_cases)}."
                if isinstance(missing_manual_cases, list) and missing_manual_cases
                else ""
            )
            warnings.append(ReadinessIssue(
                "sample_validation_manual_review_incomplete",
                "Complete manual_review.json for every rendered validation case." + missing_note,
                severity="warning",
            ))
        if checks.get("manual_clip_review_passed") is not True:
            warnings.append(ReadinessIssue(
                "sample_validation_manual_clip_review_not_passed",
                "Add a human full-clip review in manual_review.json after watching the generated clip and Seed Dance contact sheet.",
                severity="warning",
            ))
        if checks.get("manual_case_dimension_review_passed") is not True:
            warnings.append(ReadinessIssue(
                "sample_validation_manual_case_dimensions_not_passed",
                (
                    "Complete manual case dimension_scores for identity_match, character_distinctiveness, "
                    "phone_readability, platform_aesthetic, visual_integrity, and story_match with every score >= 4."
                ),
                severity="warning",
            ))
        if checks.get("manual_clip_dimension_review_passed") is not True:
            warnings.append(ReadinessIssue(
                "sample_validation_manual_clip_dimensions_not_passed",
                (
                    "Complete manual clip dimension_scores for identity_stability, temporal_motion, "
                    "acting_performance, commercial_aesthetic, seed_dance_gap, and composition_continuity "
                    "with every score >= 4."
                ),
                severity="warning",
            ))
        if checks.get("manual_blocking_issues_passed") is not True:
            warnings.append(ReadinessIssue(
                "sample_validation_manual_blocking_issues",
                "Resolve manual review blocking issues before accepting production quality.",
                severity="warning",
            ))
        if checks.get("manual_review_passed") is not True:
            warnings.append(ReadinessIssue(
                "sample_validation_manual_review_not_passed",
                "Resolve manual review failures before accepting production quality.",
                severity="warning",
            ))
        if checks.get("repair_queue_empty") is not True:
            warnings.append(ReadinessIssue(
                "sample_validation_repair_queue_not_empty",
                "Resolve every repair_queue action from validation reports before accepting production quality.",
                severity="warning",
            ))
        if quality_scorecard and quality_scorecard.get("status") not in {None, "clean"}:
            next_focus = quality_scorecard.get("next_focus") if isinstance(quality_scorecard.get("next_focus"), dict) else {}
            focus = next_focus.get("dimension") or "unknown"
            action = next_focus.get("suggested_action") or "manual_review"
            warnings.append(ReadinessIssue(
                "sample_validation_quality_scorecard_needs_repair",
                (
                    "Resolve the sample validation quality scorecard before accepting production quality. "
                    f"Next focus: {focus}; suggested action: {action}."
                ),
                severity="warning",
            ))
        production_score = checks.get(
            "quality_scorecard_production_score",
            quality_scorecard.get("production_score") if quality_scorecard else None,
        )
        if quality_scorecard and not production_score_meets_candidate_threshold(production_score):
            warnings.append(ReadinessIssue(
                "sample_validation_quality_scorecard_production_score_low",
                (
                    "Raise the sample validation quality_scorecard production_score to at least "
                    f"{MIN_COMMERCIAL_PRODUCTION_SCORE} before accepting Seed Dance candidate quality; "
                    f"current score is {production_score}."
                ),
                severity="warning",
            ))
        return {
            "status": status or "unknown",
            "path": str(path),
            "required_status": "ready_for_seed_dance_candidate",
            "quality_scorecard": quality_scorecard,
            "local_video_model": {
                "sample": sample_model,
                "current": current_model,
                "binding_present": model_binding_present,
                "binding_matches": model_binding_matches if local_video_configured else None,
            },
            "checks": {
                "render_profile": checks.get("render_profile"),
                "local_engine_sample_coverage": checks.get("local_engine_sample_coverage"),
                "render_profile_passed": checks.get("render_profile_passed"),
                "render_workflow_parameters_passed": checks.get("render_workflow_parameters_passed"),
                "sample_coverage": checks.get("sample_coverage"),
                "sample_coverage_passed": checks.get("sample_coverage_passed"),
                "image_review_present": checks.get("image_review_present"),
                "image_review_covers_rendered_cases": checks.get("image_review_covers_rendered_cases"),
                "image_review_missing_case_ids": checks.get("image_review_missing_case_ids"),
                "image_review_passed": checks.get("image_review_passed"),
                "image_platform_reference_gate_passed": checks.get("image_platform_reference_gate_passed"),
                "video_review_passed": checks.get("video_review_passed"),
                "video_identity_gate_passed": checks.get("video_identity_gate_passed"),
                "video_temporal_gate_passed": checks.get("video_temporal_gate_passed"),
                "video_aesthetic_gate_passed": checks.get("video_aesthetic_gate_passed"),
                "video_platform_reference_gate_passed": checks.get("video_platform_reference_gate_passed"),
                "video_character_distinctiveness_gate_passed": checks.get("video_character_distinctiveness_gate_passed"),
                "video_performance_gate_passed": checks.get("video_performance_gate_passed"),
                "baseline_contact_sheet_present": checks.get("baseline_contact_sheet_present"),
                "baseline_comparison_passed": checks.get("baseline_comparison_passed"),
                "manual_review_covers_rendered_cases": checks.get("manual_review_covers_rendered_cases"),
                "manual_review_missing_case_ids": checks.get("manual_review_missing_case_ids"),
                "manual_clip_review_present": checks.get("manual_clip_review_present"),
                "manual_clip_score": checks.get("manual_clip_score"),
                "manual_clip_review_passed": checks.get("manual_clip_review_passed"),
                "manual_case_dimension_review": checks.get("manual_case_dimension_review"),
                "manual_case_dimension_review_passed": checks.get("manual_case_dimension_review_passed"),
                "manual_clip_dimension_review": checks.get("manual_clip_dimension_review"),
                "manual_clip_dimension_review_passed": checks.get("manual_clip_dimension_review_passed"),
                "manual_blocking_issues": checks.get("manual_blocking_issues"),
                "manual_blocking_issues_passed": checks.get("manual_blocking_issues_passed"),
                "repair_queue_empty": checks.get("repair_queue_empty"),
                "manual_review_passed": checks.get("manual_review_passed"),
                "quality_scorecard_production_score": checks.get(
                    "quality_scorecard_production_score",
                    quality_scorecard.get("production_score") if quality_scorecard else None,
                ),
                "quality_scorecard_next_focus": checks.get(
                    "quality_scorecard_next_focus",
                    quality_scorecard.get("next_focus") if quality_scorecard else None,
                ),
            },
            "action_items": summary.get("action_items", []) if isinstance(summary.get("action_items"), list) else [],
        }

    def _project_generation_quality_check(self, project: Project, warnings: list[ReadinessIssue]) -> dict:
        project_root = storage_manager.get_project_path(project.id)
        reports: dict[str, dict] = {}
        invalid_reports: list[str] = []
        for path in sorted((project_root / "reviews").glob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                invalid_reports.append(str(path))
                continue
            if isinstance(payload, dict):
                reports[path.stem] = payload
        for path in sorted(project_root.rglob("*.quality.json")):
            if is_diagnostic_media(path):
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                invalid_reports.append(str(path))
                continue
            if isinstance(payload, dict):
                key = "quality_" + "_".join(path.relative_to(project_root).with_suffix("").parts)
                reports[key] = payload

        diagnostic_scenes = [scene.scene_number for scene in (getattr(project, "scenes", []) or [])
                             if is_diagnostic_media(getattr(scene, "image_path", None))]
        if diagnostic_scenes:
            warnings.append(ReadinessIssue("diagnostic_keyframes_preview_only",
                "Regenerate production keyframes for preview-only scenes: " + ", ".join(map(str, diagnostic_scenes)),
                severity="warning"))
        invalidate_quality_reports_without_current_media(
            reports,
            sorted(getattr(project, "scenes", []) or [], key=lambda scene: scene.scene_number),
        )
        stale_quality_reports = sorted(
            name for name, report in reports.items()
            if name.startswith("quality_")
            and isinstance(report, dict)
            and report.get("status") == "stale"
        )

        repair_items: list[dict] = []
        actions: dict[str, int] = {}
        execution = {"auto": 0, "setup_required": 0, "manual": 0}
        for name, report in reports.items():
            for item in report.get("repair_queue") or []:
                if not isinstance(item, dict):
                    continue
                copied = dict(item)
                copied["source_report"] = name
                repair_items.append(copied)
                action = copied.get("action") or "unknown"
                actions[action] = actions.get(action, 0) + 1
                mode = copied.get("execution") or "manual"
                execution[mode] = execution.get(mode, 0) + 1

        priority_rank = {"high": 0, "medium": 1, "low": 2}
        repair_items.sort(key=lambda item: (priority_rank.get(item.get("priority"), 9), item.get("stage") or "", item.get("action") or ""))
        repair_queue = {
            "total": len(repair_items),
            "actions": actions,
            "execution": execution,
            "items": repair_items[:20],
            "setup_required": [item for item in repair_items if item.get("execution") == "setup_required"][:10],
            "manual_actions": [item for item in repair_items if item.get("execution") not in {"auto", "setup_required"}][:10],
        }
        summary = {
            "status": "blocked" if repair_items or stale_quality_reports else "ready",
            "repair_queue": repair_queue,
        }
        if stale_quality_reports:
            warnings.append(ReadinessIssue(
                "stale_scene_quality_evidence",
                "Scene quality evidence is stale after media changes; regenerate and review the affected scenes.",
                severity="blocker",
            ))
        loop_plan = build_quality_loop_plan(summary, max_actions=5)
        scorecard = build_generation_quality_scorecard(reports)
        if invalid_reports:
            warnings.append(ReadinessIssue(
                "project_generation_quality_report_invalid",
                "Fix invalid project generation quality reports before accepting production quality.",
                severity="warning",
            ))
        if repair_items:
            warnings.append(ReadinessIssue(
                "project_generation_repair_queue_not_empty",
                (
                    "Resolve project generation repair_queue items before final production. "
                    f"Quality loop status: {loop_plan['status']}; next step: {loop_plan['next_step']}"
                ),
                severity="warning",
            ))
        return {
            "status": loop_plan["status"],
            "project_root": str(project_root),
            "report_count": len(reports),
            "invalid_reports": invalid_reports,
            "stale_quality_reports": stale_quality_reports,
            "repair_queue_total": len(repair_items),
            "actions": actions,
            "execution": execution,
            "selected_auto_repairs": loop_plan["selected"],
            "setup_required": loop_plan["setup_required"],
            "manual_actions": loop_plan["manual_actions"],
            "quality_scorecard": scorecard,
            "next_step": loop_plan["next_step"],
        }

    def _script_scene_map(self, project: Project) -> dict[int, dict]:
        if not project.script:
            return {}
        try:
            payload = json.loads(project.script)
        except (TypeError, ValueError):
            return {}
        if not isinstance(payload, dict):
            return {}
        result = {}
        for item in payload.get("scenes", []):
            if isinstance(item, dict) and isinstance(item.get("scene_number"), int):
                result[item["scene_number"]] = item
        return result

    def _visible_character_names(self, scene: Scene, script_scene: dict) -> list[str]:
        visible = script_scene.get("characters")
        if visible is None:
            visible = [scene.character_name] if scene.character_name and scene.character_name in (scene.visual_description or "") else []
        if isinstance(visible, str):
            visible = [visible]
        if not isinstance(visible, list):
            return []
        names = []
        for name in visible:
            if isinstance(name, str) and name.strip() and name.strip() not in names:
                names.append(name.strip())
        return names

    def _missing_identity_fields(self, identity_spec: dict | None) -> list[str]:
        required = FACIAL_FIELDS + ["wardrobe", "identity_anchor", "negative_identity"]
        if not identity_spec:
            return required
        return [field for field in required if not str(identity_spec.get(field) or "").strip()]

    def _visible_character_payload(self, project_id: int, names: list[str]) -> list[dict[str, str]]:
        if not names:
            return []
        characters = self.db.query(Character).filter(
            Character.project_id == project_id,
            Character.name.in_(names),
        ).all()
        by_name = {character.name: character for character in characters}
        return [
            {"name": name, "appearance": by_name[name].appearance or ""}
            for name in names
            if name in by_name
        ]
