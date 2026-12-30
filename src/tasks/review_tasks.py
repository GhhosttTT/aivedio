"""Quality gates shared by orchestration and direct composition calls."""

import json
import os
from pathlib import Path

from src.services.character_identity_service import load_identity_spec
from src.services.scene_context import current_item, index_scenes, script_payload
from src.database.database import get_db
from src.database.models import Project, Scene, Task, TaskStatus
from src.services.generation_review import (
    GenerationReviewService, ReviewError, file_hash, fingerprint, require_passed, write_report,
)
from src.tasks.celery_app import celery_app
from src.services import controlled_video_review
from src.services.task_recovery import load_production_video_options
from src.utils.storage import storage_manager


def current_story(project, scenes):
    original = script_payload(project)
    original_scene_map = index_scenes(original)
    scene_fields = (
        "story_beat", "precondition", "trigger", "obstacle", "single_action",
        "result_state", "environment", "character_description", "camera",
        "lighting", "atmosphere", "characters", "emotion", "shot_spec",
    )
    normalized_scenes = []
    for scene in scenes:
        source = original_scene_map.get(int(scene.scene_number), {})
        item = {
            "scene_number": scene.scene_number,
            "description": scene.visual_description,
            "dialogue": scene.dialogue,
            "speaker": scene.character_name,
        }
        # The database keeps the render-facing description, while the project
        # JSON keeps the causal shooting contract. Review both or the story
        # reviewer will see a sequence of pretty images with no state chain.
        source = current_item(scene, source)
        for field in scene_fields:
            if field in source:
                item[field] = source[field]
        normalized_scenes.append(item)
    return {
        "script": original.get("script", project.outline or project.theme or ""),
        "source_outline": project.outline or original.get("source_outline", ""),
        "script_contract": original.get("script_contract") or {},
        "characters": [
            {"name": c.name, "description": c.description}
            for c in project.characters
        ],
        "scenes": normalized_scenes,
    }


def generation_signature(project, scenes, *, require_current_assets=False):
    characters = _character_asset_evidence(project)
    if require_current_assets:
        for actor in characters:
            for key, label in (("asset_pack", "角色参考图"), ("turnaround_album", "角色画册")):
                asset = actor[key]
                if asset and (asset.get("status") != "frozen" or asset.get("invalid")):
                    issues = ", ".join(asset.get("invalid") or ["manifest"])
                    raise ReviewError(f"{actor['name']} 的{label}已失效（{issues}），请先核对并重新冻结")
    return fingerprint({"story": current_story(project, scenes), "assets": [
        {"scene": s.scene_number, "video": file_hash(Path(s.video_path)),
         "image": file_hash(Path(s.image_path)) if s.image_path else None,
         "audio": _optional_asset_hash(getattr(s, "audio_path", None)),
         "subtitle": _optional_asset_hash(getattr(s, "subtitle_path", None)),
         "audio_duration": getattr(s, "audio_duration", None) if isinstance(getattr(s, "audio_duration", None), (int, float)) else None}
        for s in scenes
    ], "character_assets": characters,
        "generation_contracts": _generation_contract_evidence(scenes),
        "motion_evidence": controlled_video_review.input_evidence(scenes),
        "image_generation_contracts": _image_generation_contract_evidence(scenes)})


def _image_generation_contract_evidence(scenes) -> list[dict]:
    """Bind keyframe reviews to the selected image provider/workflow contract."""
    evidence = []
    for scene in scenes or []:
        image_path = getattr(scene, "image_path", None)
        item = {"scene": getattr(scene, "scene_number", None), "status": "missing"}
        if isinstance(image_path, (str, Path)) and str(image_path).strip():
            report_path = Path(image_path).with_suffix(".quality.json")
            try:
                report = json.loads(report_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, TypeError, ValueError):
                report = None
            if isinstance(report, dict):
                candidates = report.get("candidates") if isinstance(report.get("candidates"), list) else []
                best_index = report.get("best_index")
                selected = next(
                    (
                        candidate for candidate in candidates
                        if isinstance(candidate, dict) and candidate.get("index") == best_index
                    ),
                    candidates[0] if candidates and isinstance(candidates[0], dict) else None,
                )
                if isinstance(selected, dict):
                    request = selected.get("request") if isinstance(selected.get("request"), dict) else {}
                    metadata = selected.get("provider_metadata") if isinstance(selected.get("provider_metadata"), dict) else {}
                    workflow = metadata.get("workflow") if isinstance(metadata.get("workflow"), dict) else {}
                    item.update({
                        "status": "present",
                        "provider": selected.get("provider"),
                        "seed": request.get("seed"),
                        "steps": request.get("steps"),
                        "cfg_scale": request.get("cfg_scale"),
                        "width": request.get("width"),
                        "height": request.get("height"),
                        "use_ipadapter": request.get("use_ipadapter"),
                        "spatial_scene_contract_hash": request.get("spatial_scene_contract_hash"),
                        "quality_pipeline": request.get("quality_pipeline"),
                        "workflow_sha256": workflow.get("workflow_sha256"),
                        "workflow_error": workflow.get("workflow_error"),
                    })
        evidence.append(item)
    return evidence


def _generation_contract_evidence(scenes) -> list[dict]:
    """Bind reviews to the provider contract that produced each video asset."""
    fields = (
        "provider_name", "provider_model", "requested_model", "requested_resolution",
        "requested_output_format", "requested_duration_seconds", "requested_generate_audio",
        "requested_reference_audio", "request_contract_hash",
    )
    evidence = []
    for scene in scenes or []:
        video_path = getattr(scene, "video_path", None)
        item = {"scene": getattr(scene, "scene_number", None), "status": "missing"}
        if isinstance(video_path, (str, Path)) and str(video_path).strip():
            metadata_path = Path(video_path).with_suffix(".provider.json")
            try:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, TypeError, ValueError):
                metadata = None
            if isinstance(metadata, dict):
                item["status"] = "present"
                item.update({key: metadata.get(key) for key in fields if key in metadata})
                contract = metadata.get("request_contract")
                if isinstance(contract, dict):
                    item["contract"] = {
                        key: contract.get(key)
                        for key in (
                            "provider_request_version", "request_mode", "model", "resolution",
                            "output_format", "duration_seconds", "generate_audio", "reference_audio_count",
                            "multi_shot", "sequence_level_multi_shot", "shot_plan_fingerprint",
                            "spatial_asset_pack",
                        )
                        if key in contract
                    }
        evidence.append(item)
    return evidence


def _character_asset_evidence(project) -> list[dict]:
    """Include frozen character assets in the review invalidation signature."""
    characters = getattr(project, "characters", []) or []
    if not isinstance(characters, (list, tuple)) or not characters:
        return []
    try:
        from src.services.character_service import get_character_manager
        from src.services.character_turnaround_album import CharacterTurnaroundAlbumService

        manager = get_character_manager()
        turnaround_service = CharacterTurnaroundAlbumService()
    except (OSError, RuntimeError, TypeError):
        manager = None
        turnaround_service = None
    evidence = []
    for character in characters:
        item = {
            "character_id": getattr(character, "id", None),
            "name": getattr(character, "name", ""),
            "appearance": getattr(character, "appearance", None),
            "asset_pack": None,
            "reference_hashes": {},
            "turnaround_album": None,
        }
        description = getattr(character, "visual_description", None)
        identity = load_identity_spec(description) if isinstance(description, str) else None
        personality = getattr(character, "personality", None)
        if isinstance(personality, str) and personality.strip():
            item["personality"] = personality.strip()
        if manager is None or turnaround_service is None:
            item["asset_pack"] = {"status": "unavailable"}
        if manager is not None:
            try:
                pack = manager.get_character_asset_pack(character.id, project.id)
                if isinstance(pack, dict):
                    item["asset_pack"] = {
                        "status": pack.get("status"),
                        "identity_spec_hash": pack.get("identity_spec_hash"),
                        "voice_profile": {
                            "voice_id": (pack.get("voice_profile") or {}).get("voice_id"),
                            "style": (pack.get("voice_profile") or {}).get("style"),
                            "language": (pack.get("voice_profile") or {}).get("language"),
                        } if isinstance(pack.get("voice_profile"), dict) else None,
                        "reference_paths": sorted(pack.get("reference_paths") or []),
                        "reference_hashes": dict(sorted((pack.get("reference_hashes") or {}).items())),
                    }
                    if getattr(character, "project_id", None) == project.id:
                        check = manager.validate_character_asset_pack(
                            character.id, project.id, identity or {}, personality=personality,
                        )
                        if check["status"] != "valid" or check.get("manifest") != pack or not identity:
                            item["asset_pack"]["invalid"] = sorted({
                                Path(issue).name for issue in check.get("stale", []) + check.get("missing", [])
                            }) or ["identity_spec" if not identity else "manifest"]
                references = manager.get_character_references(character.id, project.id)
                item["reference_hashes"] = {
                    str(path): _optional_asset_hash(path) for path in sorted(references or [])
                }
            except (OSError, TypeError, ValueError, AttributeError):
                item["asset_pack"] = {"status": "unavailable"}
        # Reuse matching frozen identity hashes so a formatting-only edit is a no-op.
        if isinstance(description, str) and description.strip():
            current_hash = fingerprint(identity or description.strip())
            if current_hash != (item["asset_pack"] or {}).get("identity_spec_hash"):
                item["live_identity_hash"] = current_hash
        if turnaround_service is not None:
            try:
                album = turnaround_service.get_album(project.id, character.id)
                if isinstance(album, dict):
                    views = album.get("views") if isinstance(album.get("views"), dict) else {}
                    item["turnaround_album"] = {
                        "status": album.get("status"),
                        "version": album.get("version"),
                        "identity_spec_hash": album.get("identity_spec_hash"),
                        "views": {
                            str(view): {
                                "sha256": value.get("sha256"),
                                "control_prompt": value.get("control_prompt"),
                            }
                            for view, value in sorted(views.items())
                            if isinstance(value, dict)
                        },
                    }
                    # The manifest describes the approved files, not what is on disk now.
                    if getattr(character, "project_id", None) == project.id:
                        check = turnaround_service.validate_album(character)
                        if check["status"] != "valid" or check.get("manifest") != album:
                            item["turnaround_album"]["invalid"] = sorted(
                                set(check.get("stale", []) + check.get("missing", []))
                            ) or ["manifest"]
            except (OSError, TypeError, ValueError, RuntimeError, AttributeError):
                item["turnaround_album"] = {"status": "unavailable"}
        evidence.append(item)
    return evidence


def _production_control_asset_evidence(project) -> dict:
    """Return stable fingerprints for the frozen visual and spatial contracts."""
    project_id = getattr(project, "id", None)
    evidence = {}
    try:
        from src.services.visual_style_assets import VisualStyleAssetService

        style_pack = VisualStyleAssetService().get_project_pack(project_id)
    except (OSError, RuntimeError, TypeError, ValueError):
        style_pack = {"status": "unavailable"}
    if isinstance(style_pack, dict):
        evidence["visual_style"] = {
            "status": style_pack.get("status", "missing"),
            "version": style_pack.get("version"),
            "source_hash": style_pack.get("source_hash"),
            "scene_style_hash": style_pack.get("scene_style_hash"),
            "style_prompt": style_pack.get("style_prompt"),
            "negative_prompt": style_pack.get("negative_prompt"),
        }
    else:
        evidence["visual_style"] = {"status": "missing"}

    try:
        from src.services.spatial_control_assets import SpatialControlAssetService

        spatial_pack = SpatialControlAssetService().get_project_pack(project_id)
    except (OSError, RuntimeError, TypeError, ValueError):
        spatial_pack = {"status": "unavailable"}
    if isinstance(spatial_pack, dict):
        evidence["spatial_control"] = {
            "status": spatial_pack.get("status", "missing"),
            "version": spatial_pack.get("version"),
            "planner_contract_version": spatial_pack.get("planner_contract_version"),
            "required_control_types": list(spatial_pack.get("required_control_types") or []),
            "project_signature": spatial_pack.get("project_signature"),
            "scenes": [
                {
                    "scene_number": item.get("scene_number"),
                    "source_hash": item.get("source_hash"),
                    "spatial_plan_hash": item.get("spatial_plan_hash"),
                    "control_references_hash": item.get("control_references_hash"),
                    "turnaround_controls_hash": item.get("turnaround_controls_hash"),
                }
                for item in spatial_pack.get("scenes", [])
                if isinstance(item, dict)
            ],
        }
    else:
        evidence["spatial_control"] = {"status": "missing"}
    return evidence


def _optional_asset_hash(path):
    return file_hash(Path(path)) if isinstance(path, (str, Path)) and path else None


def validate_generation_review_coverage(report: dict, scenes) -> dict:
    """Verify that a passed generation review covers every project scene once."""
    expected = [int(scene.scene_number) for scene in scenes]
    entries = report.get("scenes") if isinstance(report, dict) else None
    if not isinstance(entries, list):
        return {
            "passed": False, "expected": expected, "reviewed": [],
            "missing": expected, "duplicate": [], "unexpected": [],
            "not_passed": [], "reason": "per-scene review entries are missing",
        }
    numbers = [
        int(item.get("scene_number"))
        for item in entries
        if isinstance(item, dict) and str(item.get("scene_number", "")).strip().isdigit()
    ]
    expected_set = set(expected)
    number_set = set(numbers)
    duplicate = sorted({number for number in numbers if numbers.count(number) > 1})
    missing = sorted(expected_set - number_set)
    unexpected = sorted(number_set - expected_set)
    not_passed = sorted(
        int(item.get("scene_number"))
        for item in entries
        if isinstance(item, dict)
        and str(item.get("scene_number", "")).strip().isdigit()
        and int(item.get("scene_number")) in expected_set
        and item.get("status") != "passed"
    )
    passed = not missing and not duplicate and not unexpected and not not_passed and len(numbers) == len(expected)
    return {
        "passed": passed, "expected": expected, "reviewed": numbers,
        "missing": missing, "duplicate": duplicate, "unexpected": unexpected,
        "not_passed": not_passed, "reason": "ok" if passed else "per-scene review coverage is incomplete",
    }


def validate_story_review_coverage(report: dict, scenes) -> dict:
    """Verify that the nested story review covers every scene exactly once."""
    expected = [int(scene.scene_number) for scene in scenes]
    review = report.get("review") if isinstance(report, dict) else None
    reviewed = review.get("reviewed_scenes") if isinstance(review, dict) else None
    if not isinstance(reviewed, list):
        return {
            "passed": False, "expected": expected, "reviewed": [],
            "missing": expected, "duplicate": [], "unexpected": [],
            "reason": "reviewed_scenes is missing",
        }
    numbers = [int(value) for value in reviewed if str(value).strip().isdigit()]
    expected_set = set(expected)
    number_set = set(numbers)
    duplicate = sorted({number for number in numbers if numbers.count(number) > 1})
    missing = sorted(expected_set - number_set)
    unexpected = sorted(number_set - expected_set)
    passed = not missing and not duplicate and not unexpected and len(numbers) == len(expected)
    return {
        "passed": passed, "expected": expected, "reviewed": numbers,
        "missing": missing, "duplicate": duplicate, "unexpected": unexpected,
        "reason": "ok" if passed else "story review coverage is incomplete",
    }


def validate_generation_review_evidence(report: dict, scenes) -> dict:
    """Verify that each reviewed scene points to a live, matching evidence file."""
    if isinstance(report, dict) and report.get("mode") == "single_shot_smoke_test":
        return {
            "passed": False,
            "missing": [],
            "invalid": [],
            "reason": "draft smoke tests are not production review evidence",
        }
    expected = {int(scene.scene_number): scene for scene in scenes}
    missing: list[int] = []
    invalid: list[int] = []
    for item in (report.get("scenes", []) if isinstance(report, dict) else []):
        if not isinstance(item, dict) or not str(item.get("scene_number", "")).strip().isdigit():
            continue
        number = int(item["scene_number"])
        evidence_path = Path(str(item.get("report") or ""))
        if not evidence_path.is_file():
            missing.append(number)
            continue
        try:
            evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError):
            invalid.append(number)
            continue
        scene = expected.get(number)
        expected_hash = (
            file_hash(Path(scene.video_path))
            if scene and scene.video_path and Path(scene.video_path).is_file()
            else None
        )
        if (
            not isinstance(evidence, dict)
            or evidence.get("status") != "passed"
            or not expected_hash
            or evidence.get("video_sha256") != expected_hash
        ):
            invalid.append(number)
    passed = not missing and not invalid
    return {
        "passed": passed,
        "missing": sorted(set(missing)),
        "invalid": sorted(set(invalid)),
        "reason": "ok" if passed else "scene review evidence is missing or stale",
    }


def require_generation_review(project, scenes):
    require_story_review(project, scenes)
    path = storage_manager.get_project_path(project.id) / "reviews" / "generation.json"
    if not path.is_file():
        raise ReviewError("Missing sampled-frame review; run review_generation before composing")
    report = json.loads(path.read_text(encoding="utf-8"))
    require_passed(report)
    coverage = validate_generation_review_coverage(report, scenes)
    if not coverage["passed"]:
        raise ReviewError(
            "Generation review does not cover every scene: "
            f"missing={coverage['missing']}, duplicate={coverage['duplicate']}, "
            f"unexpected={coverage['unexpected']}, not_passed={coverage['not_passed']}"
        )
    if report.get("input_hash") != generation_signature(project, scenes, require_current_assets=True):
        raise ReviewError("Story or media changed after review; rerun sampled-frame review")
    evidence = validate_generation_review_evidence(report, scenes)
    if not evidence["passed"]:
        raise ReviewError(
            "Generation review evidence is missing or stale: "
            f"missing={evidence['missing']}, invalid={evidence['invalid']}"
        )
    return report


def require_story_review(project, scenes):
    path = storage_manager.get_project_path(project.id) / "reviews" / "production_story.json"
    if not path.is_file():
        raise ReviewError("Missing production story review")
    review = json.loads(path.read_text(encoding="utf-8"))
    require_passed(review)
    coverage = validate_story_review_coverage(review, scenes)
    if not coverage["passed"]:
        raise ReviewError(
            "Story review does not cover every scene: "
            f"missing={coverage['missing']}, duplicate={coverage['duplicate']}, "
            f"unexpected={coverage['unexpected']}"
        )
    if review.get("input_hash") != fingerprint(current_story(project, scenes)):
        raise ReviewError("Story changed after review")


@celery_app.task(bind=True, name="review_generation")
def review_generation_task(self, project_id: int, task_id: int):
    db = next(get_db())
    root = storage_manager.get_project_path(project_id) / "reviews"
    report = {"status": "error", "scenes": []}
    try:
        project = db.query(Project).filter(Project.id == project_id).first()
        scenes = db.query(Scene).filter(Scene.project_id == project_id).order_by(Scene.scene_number).all()
        if not project or not scenes or any(not s.video_path for s in scenes):
            raise ReviewError("All scene videos are required for review")
        require_story_review(project, scenes)
        # These are process-local resources; the single GPU worker owns them.
        from src.services.llm_service import cleanup_llm_service
        from src.services.svd_service import cleanup_svd_service
        cleanup_llm_service()
        cleanup_svd_service()
        for scene in scenes:
            error = controlled_video_review.scene_error(scene)
            if error:
                raise ReviewError(f"镜头 {scene.scene_number} {error}")
        report["input_hash"] = generation_signature(project, scenes, require_current_assets=True)
        production_options = load_production_video_options(project_id, task_id) or {}
        explicit_draft_run = bool(production_options.get("draft"))
        if len(scenes) == 1 and explicit_draft_run and os.getenv("ENABLE_DRAFT_MEDIA_FALLBACK", "false").lower() in {"1", "true", "yes", "on"}:
            raise ReviewError("Draft smoke tests cannot enter production review")
        reviewer = GenerationReviewService()
        references = {}
        from src.tasks.image_tasks import _visual_character, _get_reference_image
        from src.tasks.video_tasks import _scene_review_payload
        for scene in scenes:
            if scene.image_path:
                metadata = Path(scene.image_path).with_suffix(".generation.json")
                if metadata.is_file() and json.loads(metadata.read_text(encoding="utf-8")).get("status") == "draft":
                    raise ReviewError("Draft media cannot pass production review")
            character = _visual_character(scene, project_id, db)
            reference = None
            if character:
                reference = _get_reference_image(character, project_id, scene) or references.setdefault(character.id, scene.image_path)
            payload = _scene_review_payload(scene, project_id, db)
            payload["identity"] = character.appearance if character else None
            result = reviewer.review_video(scene.video_path, payload, root / f"scene_{scene.id}.json", reference)
            report["scenes"].append({"scene_id": scene.id, "scene_number": scene.scene_number,
                                     "status": result["status"], "average": result.get("average"),
                                     "report": str(root / f"scene_{scene.id}.json")})
        # Refresh ORM fields as well as file digests after a long sampled-frame review.
        db.expire_all()
        if report["input_hash"] != generation_signature(project, scenes, require_current_assets=True):
            raise ReviewError("Story or media changed during review; rerun sampled-frame review")
        report["status"] = "passed" if all(s["status"] == "passed" for s in report["scenes"]) else "needs_review"
        write_report(root / "generation.json", report)
        require_passed(report)
        return report
    except Exception as exc:
        report["error"] = str(exc)
        write_report(root / "generation.json", report)
        task = db.query(Task).filter(Task.id == task_id, Task.project_id == project_id).first()
        if task:
            task.status = TaskStatus.FAILED
            task.error_message = f"Quality review requires attention: {root / 'generation.json'}: {exc}"
            db.commit()
        raise
    finally:
        db.close()
