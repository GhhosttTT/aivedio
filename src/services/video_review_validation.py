"""Recheck saved video evidence before reusing a clip, sample or master."""

from src.config import settings
from src.services.generation_review import is_valid_review_score


REQUIRED_BASELINE_GATES = {
    "sufficient_temporal_samples",
    "duration_close",
    "fps_close",
    "pixel_format_not_lower",
    "resolution_not_lower",
    "aspect_ratio_close",
    "motion_not_static",
    "sharpness_not_collapsed",
    "exposure_close",
    "brightness_stable",
    "no_prolonged_static_run",
    "no_prolonged_black_run",
    "black_frame_ratio_acceptable",
    "no_temporal_exposure_jumps",
    "stable_motion_cadence",
    "no_temporal_visual_resets",
    "no_extreme_temporal_visual_reset",
    "audio_presence_matches",
    "audio_duration_close",
    "audio_signal_usable",
    "audio_not_clipped",
    "audio_start_aligned",
    "audio_level_close",
    "audio_rms_close",
    "visual_structure_reference_available",
    "visual_structure_not_diverged",
}

def baseline_gates_passed(report: object) -> bool:
    """Reuse only complete objective comparisons meeting the same 4/5 floor as the exporter."""
    if not isinstance(report, dict) or report.get("kind") != "seed_dance_baseline_comparison":
        return False
    gates, score, minimum = report.get("gates"), report.get("score"), report.get("min_score")
    return (
        report.get("status") == "passed" and not report.get("error")
        and isinstance(gates, dict) and all(gates.get(key) is True for key in REQUIRED_BASELINE_GATES)
        and is_valid_review_score(score) and is_valid_review_score(minimum)
        and score >= minimum >= 4.0
    )


def gate_passed(gate: object, *, require_average: bool = False) -> bool:
    """Older sidecars only retained a status. Any included details must agree."""
    if not isinstance(gate, dict) or gate.get("status") != "passed":
        return False
    if gate.get("error") or gate.get("missing") or gate.get("low"):
        return False
    minimum = gate.get("min_score", 0)
    if not is_valid_review_score(minimum):
        return False
    if require_average or "average" in gate:
        average = gate.get("average")
        if not is_valid_review_score(average) or average < minimum:
            return False
    if "scores" in gate:
        scores = gate["scores"]
        if not isinstance(scores, dict) or not scores:
            return False
        for entry in scores.values():
            score = entry.get("score") if isinstance(entry, dict) else None
            if not is_valid_review_score(score) or score < minimum:
                return False
    return True


def feature_error(review: dict, *, require_reference: bool = True) -> str | None:
    if "platform_score" in review:
        score = review["platform_score"]
        if not is_valid_review_score(score) or score < settings.GENERATION_VIDEO_PLATFORM_MIN_SCORE:
            return f"platform score={score} below {settings.GENERATION_VIDEO_PLATFORM_MIN_SCORE} or invalid"
    for field, title, required in (
        ("video_aesthetic_gate", "aesthetic", True),
        ("platform_reference_gate", "platform reference", require_reference),
        ("character_distinctiveness_gate", "character distinctiveness", False),
        ("video_performance_gate", "performance", True),
    ):
        if (required or field in review) and not gate_passed(review.get(field)):
            return f"{title} gate failed"
    return None


def normalized_review_error(review: object, *, require_reference: bool = True) -> str | None:
    if not isinstance(review, dict):
        return "missing final normalized video review"
    if review.get("status") != "passed":
        return f"final normalized video review status={review.get('status') or 'unknown'}"
    if review.get("error"):
        return "final normalized video review contains an error"
    average = review.get("average")
    if not is_valid_review_score(average) or average < settings.GENERATION_VIDEO_MIN_SCORE:
        return f"final normalized video average={average} below {settings.GENERATION_VIDEO_MIN_SCORE} or invalid"
    if "gate_evidence_complete" in review and review["gate_evidence_complete"] is not True:
        return "final normalized video review evidence is incomplete"
    if "gate_scores" in review or "gate_evidence_complete" in review:
        scores = review.get("gate_scores")
        for key, title, minimum in (
            ("facial_identity", "facial identity", settings.GENERATION_VIDEO_IDENTITY_MIN_SCORE),
            ("identity_consistency", "identity consistency", settings.GENERATION_VIDEO_IDENTITY_MIN_SCORE),
            ("temporal_consistency", "temporal", settings.GENERATION_VIDEO_TEMPORAL_MIN_SCORE),
        ):
            value = scores.get(key) if isinstance(scores, dict) else None
            if not is_valid_review_score(value) or value < minimum:
                return f"final normalized video {title} gate failed"
    metrics = review.get("technical_metrics")
    if isinstance(metrics, dict) and "face_identity_audit" in metrics:
        audit = metrics["face_identity_audit"]
        if not isinstance(audit, dict) or audit.get("status") != "passed":
            return "final normalized video face identity audit failed"
    reason = feature_error(review, require_reference=require_reference)
    return f"final normalized video {reason}" if reason else None
