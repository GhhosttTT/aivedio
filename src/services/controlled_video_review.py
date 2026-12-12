"""Verify controlled shots again when promoting a sample or assembling an episode."""

from __future__ import annotations

import json
from pathlib import Path

from src.config import settings
from src.services import ltx_union, motion_track_review, motion_tracks, pose_review, union_reference
from src.services.generation_review import file_hash


def final_video_reviews_passed(final_reviews: list[dict]) -> bool:
    if not final_reviews:
        return True
    for review in final_reviews:
        if review.get("status") != "passed":
            return False
        if float(review.get("average") or 0) < settings.GENERATION_VIDEO_MIN_SCORE:
            return False
        gate_scores = review.get("gate_scores") if isinstance(review.get("gate_scores"), dict) else {}
        if gate_scores:
            if float(gate_scores.get("facial_identity") or 0) < settings.GENERATION_VIDEO_IDENTITY_MIN_SCORE:
                return False
            if float(gate_scores.get("identity_consistency") or 0) < settings.GENERATION_VIDEO_IDENTITY_MIN_SCORE:
                return False
            if float(gate_scores.get("temporal_consistency") or 0) < settings.GENERATION_VIDEO_TEMPORAL_MIN_SCORE:
                return False
        platform_score = review.get("platform_score")
        if isinstance(platform_score, (int, float)) and platform_score < settings.GENERATION_VIDEO_PLATFORM_MIN_SCORE:
            return False
        aesthetic_gate = review.get("video_aesthetic_gate")
        if not isinstance(aesthetic_gate, dict) or aesthetic_gate.get("status") != "passed":
            return False
        distinctiveness_gate = review.get("character_distinctiveness_gate")
        if isinstance(distinctiveness_gate, dict) and distinctiveness_gate.get("status") != "passed":
            return False
        performance_gate = review.get("video_performance_gate")
        if not isinstance(performance_gate, dict) or performance_gate.get("status") != "passed":
            return False
    return True


def _controlled_sample_passes(report, engine):
    review = report.get("final_video_review")
    if not isinstance(review, dict) or not final_video_reviews_passed([review]):
        return False
    metadata = review.get("provider_metadata")
    metrics = review.get("technical_metrics")
    if not isinstance(metadata, dict) or not isinstance(metrics, dict):
        return False
    contract = metadata.get("request_contract")
    if not isinstance(contract, dict) or not isinstance(contract.get("local_engine_route"), dict):
        return False
    route = contract["local_engine_route"]
    assets = {item.get("role"): item.get("sha256") for item in (contract.get("engine_assets") or [])
              if isinstance(item, dict)}
    try:
        digest = file_hash(Path(review["path"]))
    except (OSError, KeyError, TypeError, ValueError):
        return False
    union = engine.get("model_profile") in ltx_union.PROFILES.values()
    return (
        report.get("status") == "passed" and not review.get("error")
        and report.get("video_sha256") == review.get("video_sha256") == digest
        and metadata.get("provider_name") == "local_comfyui"
        and report.get("selected_provider_metadata") == metadata
        and route.get("model_profile") == engine.get("model_profile")
        and route.get("engine_id") == engine.get("engine_id")
        and (union or "motion_tracks" in (route.get("requested_capabilities") or []))
        and bool(engine.get("workflow_sha256"))
        and assets.get("workflow") == engine.get("workflow_sha256")
        and assets.get("workflow_bindings", "") == engine.get("binding_sha256", "")
        and (union_reference.matches(metrics, contract, digest, final=True) if union else (
            engine.get("model_profile") == motion_tracks.PROFILE
            and motion_track_review.matches(metrics.get("motion_track_adherence"), contract.get("motion_tracks"), digest)
        ))
    )


def controlled_sample_passes(report, engine):
    try:
        return _controlled_sample_passes(report, engine)
    except (OSError, TypeError, ValueError, KeyError, AttributeError, ArithmeticError):
        return False


def sample_record(review, union=None):
    clip = Path(review["path"])
    quality = clip.with_suffix(".quality.json")
    record = {"path": str(clip), "sha256": review["video_sha256"],
              "quality_sha256": file_hash(quality) if quality.is_file() else None}
    if union:
        record["union_control"] = union
    return record


def sample_current(sample, engine, directory):
    try:
        clip = Path(sample["path"]).resolve()
        quality = clip.with_suffix(".quality.json")
        if (not clip.is_relative_to(directory.resolve()) or quality.is_symlink()
                or file_hash(clip) != sample["sha256"] or file_hash(quality) != sample["quality_sha256"]):
            return False
        report = json.loads(quality.read_text(encoding="utf-8"))
        review = report["final_video_review"]
        return (Path(review["path"]).resolve() == clip
                and sample.get("union_control") == review["provider_metadata"]["request_contract"].get("union_control")
                and controlled_sample_passes(report, engine))
    except (OSError, TypeError, KeyError, ValueError, RuntimeError, AttributeError):
        return False


def _quality(scene):
    return Path(scene.video_path).with_suffix(".quality.json")


def _verify_scene(scene, report):
    review = report.get("final_video_review") or {}
    metadata = review.get("provider_metadata") or {}
    contract = metadata.get("request_contract") or {}
    spec = getattr(scene, "shot_spec", None)
    plan = {"shot_spec": spec}
    mode = ltx_union.mode(plan)
    tracks = motion_tracks.plan_tracks(plan)
    route = contract.get("local_engine_route") or {}
    profile = route.get("model_profile")
    if not mode and not tracks:
        if ("union_control" in contract or "motion_tracks" in contract or
                profile in (motion_tracks.PROFILE, *ltx_union.PROFILES.values())):
            raise ValueError("镜头运动控制已移除，请重新生成")
        return
    clip = Path(scene.video_path)
    digest = file_hash(clip)
    metrics = review["technical_metrics"]
    if (report.get("status") != "passed" or review.get("status") != "passed" or review.get("error")
            or not (report["video_sha256"] == review["video_sha256"] == digest)
            or metadata["provider_name"] != "local_comfyui"
            or metadata != report["selected_provider_metadata"]):
        raise ValueError("动作审核与当前成片不一致")
    sidecar = json.loads(clip.with_suffix(".final_review.json").read_text(encoding="utf-8"))
    if sidecar["video_sha256"] != digest or sidecar.get("status") != "passed":
        raise ValueError("成片审核已失效")
    opening = file_hash(Path(scene.image_path))
    if not any(item.get("role") == "reference_image" and item.get("index") is None
               and item.get("sha256") == opening for item in contract["reference_assets"]):
        raise ValueError("动作首帧已改变，请重新生成")
    if mode:
        record = contract["union_control"]
        source = Path(spec["motion_reference_video"])
        if getattr(scene, "project_id", None) is not None:
            union_reference.require_project_source(scene.project_id, source)
        if (record["mode"] != mode or source.resolve() != Path(record["source"]).resolve()
                or not union_reference.matches(metrics, contract, digest, final=True)):
            raise ValueError("参考视频或成片动作证据已失效，请重新生成并审核")
    else:
        frames = motion_tracks.track_frame_count(contract["duration_seconds"], contract["fps"], 10000)
        signature = motion_tracks.track_signature(tracks, frames, contract["width"], contract["height"])
        if (profile != motion_tracks.PROFILE or signature != contract["motion_tracks"]
                or not motion_track_review.matches(metrics.get("motion_track_adherence"), signature, digest)):
            raise ValueError("手绘轨迹或成片跟踪证据已失效，请重新生成并审核")


def scene_error(scene, report=None):
    try:
        if report is None:
            if not ltx_union.independent_scene(scene):
                return None
            report = json.loads(_quality(scene).read_text(encoding="utf-8"))
        _verify_scene(scene, report)
    except (TypeError, KeyError, OSError, ValueError, RuntimeError, ArithmeticError, AttributeError) as exc:
        return f"运动控制审核失败 {exc}"
    return None


def input_evidence(scenes):
    """Include current media and policy when deciding whether an old episode may be reused."""
    result = []
    for scene in scenes:
        if not ltx_union.independent_scene(scene):
            continue
        spec = scene.shot_spec
        item = {"scene": scene.scene_number, "spec": spec}
        result.append(item)
        if spec.get("union_control"):
            item.update(score=settings.GENERATION_VIDEO_DRIVING_MOTION_MIN_SCORE,
                        direction=settings.GENERATION_VIDEO_DRIVING_MOTION_MIN_DIRECTION_SIMILARITY)
            if spec["union_control"] == "pose":
                item.update(method=pose_review.METHOD, model=pose_review.MODEL_SHA256,
                            policy=[pose_review.MIN_COVERAGE, pose_review.MIN_RANGE, pose_review.MIN_SIMILARITY,
                                    pose_review.MAX_MEAN_ERROR, pose_review.MAX_P90_ERROR])
        else:
            item["method"] = motion_track_review.METHOD
        try:
            if not getattr(scene, "video_path", None):
                continue
            item["video"] = file_hash(Path(scene.video_path))
            item["opening"] = file_hash(Path(scene.image_path))
            item["quality"] = file_hash(_quality(scene))
            item["review"] = file_hash(Path(scene.video_path).with_suffix(".final_review.json"))
            item["current"] = scene_error(scene) is None
        except (OSError, TypeError, ValueError, AttributeError):
            item["current"] = False
    return result
