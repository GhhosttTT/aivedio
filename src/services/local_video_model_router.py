"""Select the local video model per atomic shot."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from src.config import settings


@dataclass(frozen=True)
class LocalVideoModelDecision:
    model: str
    workflow_path: str
    reason: str
    identity_priority: str
    motion_priority: str


def _configured(name: str, default: str = "") -> str:
    value = os.getenv(name)
    if value is not None:
        return value.strip()
    return str(getattr(settings, name, default) or "").strip()


def _workflow_path(model: str) -> str:
    names = {
        "svd": "COMFYUI_VIDEO_WORKFLOW_PATH",
        "wan": "COMFYUI_WAN_VIDEO_WORKFLOW_PATH",
        "ltx": "COMFYUI_LTX_VIDEO_WORKFLOW_PATH",
    }
    return _configured(names[model])


def _plan_text(plan: dict, *keys: str) -> str:
    return " ".join(str(plan.get(key) or "") for key in keys).strip().lower()


def choose_local_video_model(
    shot_plan: dict | None = None,
    override: str | None = None,
) -> LocalVideoModelDecision:
    """Choose SVD for identity-critical shots and Wan for harder motion.

    ``LOCAL_VIDEO_MODEL`` remains an explicit override. LTX is intentionally
    explicit-only until its identity audit is competitive with SVD.
    """
    plan = shot_plan if isinstance(shot_plan, dict) else {}
    configured = str(override or _configured("LOCAL_VIDEO_MODEL", "auto")).strip().lower()
    if configured in {"svd", "wan", "ltx"}:
        return LocalVideoModelDecision(
            configured,
            _workflow_path(configured),
            "explicit_local_video_model_override",
            "explicit",
            "explicit",
        )

    role = str(plan.get("shot_role") or "").strip().lower()
    action = str(plan.get("action_intensity") or "").strip().lower()
    camera = _plan_text(plan, "camera_movement", "edit_intent", "performance_direction")
    prompt = _plan_text(plan, "director_prompt", "single_action", "trigger")
    visible = plan.get("visible_characters") or plan.get("characters") or []
    try:
        visible_count = len(visible)
    except TypeError:
        visible_count = 0
    signal = f"{action} {camera} {prompt}"
    motion_terms = ("high", "violent", "dynamic", "fight", "chase", "run", "track", "pan", "dolly")
    motion_required = any(term in signal for term in motion_terms)
    multi_character = visible_count > 1
    motion_roles = {"action", "chase", "fight", "transition", "wide_action", "performance_action"}
    if motion_required or multi_character or role in motion_roles:
        return LocalVideoModelDecision(
            "wan", _workflow_path("wan"),
            "prompt_conditioned_motion_or_multi_character_shot", "balanced", "high",
        )
    reason = "identity_critical_single_subject_shot"
    if action and role not in {"establishing", "close_up", "close-up", "reaction", "dialogue", "insert", "performance"}:
        reason = "conservative_identity_default_for_local_shot"
    return LocalVideoModelDecision("svd", _workflow_path("svd"), reason, "high", "controlled")


def local_video_model_candidates(
    shot_plan: dict | None = None,
    render_mode: str = "production",
) -> list[str]:
    """Return ordered local engines to compare for one shot.

    Preview remains one-pass so the UI stays responsive. Production compares
    the routed engine with the complementary local engine when auto mode is
    enabled; the existing quality gates decide which result is promoted.
    """
    configured = _configured("LOCAL_VIDEO_MODEL", "auto").lower()
    primary = choose_local_video_model(shot_plan).model
    if configured in {"svd", "wan", "ltx"}:
        return [configured if configured in {"svd", "wan", "ltx"} else primary]
    if str(render_mode).lower() == "preview":
        preview_model = str(
            _configured("GENERATION_VIDEO_PREVIEW_MODEL", "svd") or "svd"
        ).strip().lower()
        if preview_model not in {"svd", "wan", "ltx"}:
            preview_model = "svd"
        return [preview_model]
    alternate = "wan" if primary == "svd" else "svd"
    return [primary, alternate]


def validate_local_video_model_decision(decision: LocalVideoModelDecision) -> None:
    if decision.model not in {"svd", "wan", "ltx"}:
        raise ValueError(f"Unsupported local video model: {decision.model}")
    if not decision.workflow_path:
        raise ValueError(f"No workflow configured for local video model: {decision.model}")
    path = Path(decision.workflow_path)
    if not path.is_absolute():
        path = Path.cwd() / path
    if not path.is_file():
        raise ValueError(f"Local video workflow does not exist for {decision.model}: {path}")
