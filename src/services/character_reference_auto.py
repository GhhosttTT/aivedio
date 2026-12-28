"""
角色参考图自动生成服务
自动生成高质量的正面角色头像，用于后续的角色一致性生成
"""
import json
import re
from pathlib import Path
from typing import Dict, Optional
from loguru import logger

from src.config import settings
from src.services.character_reference_generator import CharacterReferenceGenerator
from src.services.comfyui_service import ComfyUIError, ComfyUIService, ComfyUIWaitTimeout, ComfyUIRecoverableWaitTimeout
from src.services.generation_quality_policy import image_quality_budget
from src.services.generation_review import ReviewError, file_hash, fingerprint, write_report
from src.services.generation_provider import release_generation_resources
from src.services.image_quality_service import ImageQualitySelector
from src.services.llm_service import get_llm_service
from src.services.character_turnaround_album import PRODUCTION_TURNAROUND_VIEWS
from src.services.turnaround_quality import attach_turnaround_quality_gate, turnaround_expected_features


class CharacterReferenceAutoGenerator:
    """角色参考图自动生成器"""
    
    def __init__(self, comfyui_service: Optional[ComfyUIService] = None, generator: Optional[CharacterReferenceGenerator] = None):
        self.comfyui = comfyui_service or ComfyUIService()
        self.llm_service = None
        self._owns_generator = generator is None
        self.generator = generator or CharacterReferenceGenerator()

    def _character_data(self, name, role, personality, identity_spec=None):
        if identity_spec:
            return {
                **identity_spec,
                "name": name, "age": identity_spec.get("age", identity_spec.get("age_range", "adult")),
                "gender": identity_spec.get("gender") or (
                    identity_spec.get("gender_presentation")
                    if "unspecified" not in str(identity_spec.get("gender_presentation", "unspecified")) else "person"
                ),
                "ethnicity": identity_spec.get("ethnicity", ""),
                "body_type": identity_spec.get("body_type", "natural body proportions"),
                "height": identity_spec.get("height", "average adult height"),
                "outfit_details": identity_spec.get("wardrobe") or identity_spec.get("outfit_details", "consistent outfit"),
                "distinctive_features": identity_spec.get("distinctive_mark") or identity_spec.get("distinctive_features", ""),
            }
        if self._owns_generator and self.generator.llm_service is None:
            self.llm_service = get_llm_service()
            self.generator.llm_service = self.llm_service
        return self.generator.generate_character_description(character_name=name, role=role, personality=personality)
        
    def generate_character_reference(
        self,
        character_name: str,
        role: str = "主角",
        personality: str = "自信、专业",
        save_dir: str = "./storage/characters",
        identity_spec: Optional[Dict] = None,
    ) -> Dict:
        """
        自动生成角色参考图
        
        流程：
        1. LLM 生成详细角色描述
        2. 生成正面特写提示词
        3. 使用 ComfyUI 生成高质量正面头像
        4. 保存为角色参考图
        
        Args:
            character_name: 角色名称
            role: 角色身份
            personality: 性格特点
            save_dir: 保存目录
            
        Returns:
            {
                "success": bool,
                "character_data": Dict,  # LLM 生成的角色描述
                "reference_image_path": str,  # 生成的参考图路径
                "message": str
            }
        """
        try:
            logger.info(f"开始为角色 '{character_name}' 生成参考图")
            
            # 步骤 1: 使用 LLM 生成详细的角色描述
            logger.info("步骤 1/4: LLM 生成角色描述...")
            character_data = self._character_data(character_name, role, personality, identity_spec)
            logger.info(f"角色描述生成成功: {json.dumps(character_data, ensure_ascii=False)[:200]}")
            
            # 步骤 2: 生成正面特写的提示词
            logger.info("步骤 2/4: 生成正面特写提示词...")
            reference_prompts = self.generator.generate_reference_prompts(character_data)
            front_prompt = reference_prompts["front_closeup"]
            
            logger.info(f"正面特写提示词: {front_prompt['prompt'][:150]}...")
            
            # 步骤 3: 使用 ComfyUI 生成正面头像（不使用 IP-Adapter）
            logger.info("步骤 3/4: 使用 ComfyUI 生成正面头像...")
            
            # 构建高质量的正面头像提示词
            positive_prompt = front_prompt["prompt"]
            negative_prompt = front_prompt["negative"]
            
            # 确保是正面清晰人像
            positive_prompt += (
                ", front view, looking at camera, clear face, consistent facial identity reference, "
                "portrait photography, commercial lighting, natural skin texture, sharp focus on face"
            )
            
            result = self._generate_and_select_reference(
                character_name=character_name,
                character_data=character_data,
                prompt=positive_prompt,
                negative_prompt=negative_prompt,
                count=max(1, settings.GENERATION_IMAGE_CANDIDATES),
                save_dir=save_dir,
            )
            reference_path = result["reference_image_path"]
            
            return {
                "success": True,
                "character_data": character_data,
                "reference_image_path": str(reference_path),
                "candidate_images": result["candidate_images"],
                "quality_report": result["quality_report"],
                "reference_prompts": reference_prompts,
                "message": f"角色 '{character_name}' 参考图生成成功"
            }
            
        except Exception as e:
            logger.error(f"生成角色参考图失败: {e}", exc_info=True)
            return {
                "success": False,
                "character_data": {},
                "reference_image_path": None,
                "message": f"生成失败: {str(e)}"
            }
    
    def generate_multiple_references(
        self,
        character_name: str,
        role: str = "主角",
        personality: str = "自信、专业",
        count: int = 3,
        save_dir: str = "./storage/characters",
        identity_spec: Optional[Dict] = None,
    ) -> Dict:
        """
        生成多个不同角度的角色参考图
        
        Args:
            character_name: 角色名称
            role: 角色身份
            personality: 性格特点
            count: 生成数量
            save_dir: 保存目录
            
        Returns:
            生成的参考图列表
        """
        try:
            logger.info(f"开始为角色 '{character_name}' 生成 {count} 张参考图")
            
            # 生成角色描述
            character_data = self._character_data(character_name, role, personality, identity_spec)
            
            # 生成提示词
            reference_prompts = self.generator.generate_reference_prompts(character_data)
            
            prompt_data = reference_prompts["front_closeup"]
            positive_prompt = (
                prompt_data["prompt"]
                + ", front view, looking at camera, clear face, consistent facial identity reference, "
                "portrait photography, commercial lighting, natural skin texture"
            )
            negative_prompt = prompt_data["negative"]
            selected = self._generate_and_select_reference(
                character_name=character_name,
                character_data=character_data,
                prompt=positive_prompt,
                negative_prompt=negative_prompt,
                count=count,
                save_dir=save_dir,
            )
            
            return {
                "success": True,
                "character_data": character_data,
                "reference_images": selected["candidate_images"],
                "reference_image_path": selected["reference_image_path"],
                "quality_report": selected["quality_report"],
                "reference_prompts": reference_prompts,
                "message": f"成功生成 {len(selected['candidate_images'])} 张候选参考图，并选择最佳定妆图"
            }
            
        except Exception as e:
            logger.error(f"生成多张参考图失败: {e}", exc_info=True)
            return {
                "success": False,
                "character_data": {},
                "reference_images": [],
                "message": f"生成失败: {str(e)}"
            }

    def generate_turnaround_album(
        self,
        character_name: str,
        role: str = "主角",
        personality: str = "自信、专业",
        count_per_view: int = 3,
        save_dir: str = "./storage/characters",
        identity_spec: Optional[Dict] = None,
        identity_reference_image: Optional[str] = None,
        review_front: bool = False,
    ) -> Dict:
        """
        Generate production character-sheet candidates and select the best image per view.

        The selected views are meant to be frozen by CharacterTurnaroundAlbumService
        before final production.
        """
        try:
            logger.info(f"开始为角色 '{character_name}' 生成生产级立体画册")
            character_data = self._character_data(character_name, role, personality, identity_spec)
            reference_prompts = self.generator.generate_reference_prompts(character_data)
            if identity_reference_image and not Path(identity_reference_image).is_file():
                raise ValueError("The selected character identity reference image does not exist")
            if not identity_reference_image:
                front = reference_prompts["front_closeup"]
                portrait = self._generate_and_select_reference(
                    character_name, character_data, front["prompt"], front["negative"],
                    count_per_view, save_dir, final_name="identity_master_selected.png",
                    candidate_prefix="identity_master_candidate", report_name="identity_master_quality.json",
                    generation_context={"identity_spec_hash": fingerprint(identity_spec) if identity_spec else None},
                )
                identity_reference_image = portrait["reference_image_path"]
            view_prompts = self._turnaround_view_prompts(reference_prompts, character_data)
            selected_views = {}
            quality_reports = {}
            candidate_images = {}
            for view, prompt_data in view_prompts.items():
                # Reuse the master as a reference; it still needs independent
                # turnaround validation before an album can be frozen.
                # A frozen album requires the same independent feature review
                # for the front view as for the other seven views.
                if view == "front" and identity_reference_image and not review_front:
                    selected_views[view] = identity_reference_image
                    candidate_images[view] = [identity_reference_image]
                    quality_reports[view] = {
                        "kind": "identity_master_reuse",
                        "status": "not_reviewed",
                        "reference_image": identity_reference_image,
                        "reason": "front turnaround reuses the identity master without a separate view review",
                    }
                    continue
                selected = self._generate_and_select_reference(
                    character_name=character_name,
                    character_data=character_data,
                    prompt=prompt_data["prompt"],
                    negative_prompt=prompt_data["negative"],
                    count=count_per_view,
                    save_dir=save_dir,
                    final_name=f"turnaround_{view}_selected.png",
                    candidate_prefix=f"turnaround_{view}_candidate",
                    report_name=f"turnaround_{view}_quality.json",
                    review_payload=_turnaround_review_payload(character_name, character_data, view),
                    turnaround_view=view,
                    reference_image=identity_reference_image,
                    generation_context={
                        "turnaround_contract": prompt_data["turnaround_contract"],
                        "identity_spec_hash": fingerprint(identity_spec) if identity_spec else None,
                    },
                    honor_requested_count=True,
                )
                selected_views[view] = selected["reference_image_path"]
                quality_reports[view] = selected["quality_report"]
                candidate_images[view] = selected["candidate_images"]
            return {
                "success": True,
                "character_data": character_data,
                "selected_views": selected_views,
                "candidate_images": candidate_images,
                "quality_reports": quality_reports,
                "reference_prompts": reference_prompts,
                "identity_reference_image": identity_reference_image,
                "message": f"角色 '{character_name}' 生产级立体画册生成成功",
            }
        except ReviewError as e:
            logger.warning(f"生产级立体画册质量门禁未通过: {e}")
            return {
                "success": False,
                "error_type": "quality_gate",
                "character_data": {},
                "selected_views": {},
                "candidate_images": {},
                "quality_reports": {},
                "message": f"立体画册质量门禁未通过：{e}",
            }
        except Exception as e:
            logger.error(f"生成生产级立体画册失败: {e}", exc_info=True)
            return {
                "success": False,
                "error_type": "internal",
                "character_data": {},
                "selected_views": {},
                "candidate_images": {},
                "quality_reports": {},
                "message": f"生成失败: {str(e)}",
            }

    def _generate_and_select_reference(
        self,
        character_name: str,
        character_data: Dict,
        prompt: str,
        negative_prompt: str,
        count: int,
        save_dir: str,
        final_name: str = "reference_selected.png",
        candidate_prefix: str = "reference_candidate",
        report_name: str = "reference_quality.json",
        review_payload: Optional[Dict] = None,
        turnaround_view: Optional[str] = None,
        generation_context: Optional[Dict] = None,
        reference_image: Optional[str] = None,
        honor_requested_count: bool = False,
    ) -> Dict:
        safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", character_name).replace(" ", "_").strip(" .") or "character"
        character_dir = Path(save_dir) / safe_name
        character_dir.mkdir(parents=True, exist_ok=True)
        final_path = character_dir / final_name
        selector = ImageQualitySelector()
        candidates = []
        quality_budget = image_quality_budget()
        count = (
            max(1, min(count, quality_budget.max_candidates))
            if honor_requested_count
            else max(1, min(max(count, quality_budget.candidate_count), quality_budget.max_candidates))
        )
        import hashlib
        from src.services.llm_service import cleanup_llm_service
        cleanup_llm_service()
        if self._owns_generator:
            self.generator.llm_service = None
            self.llm_service = None
        reference_sha256 = file_hash(Path(reference_image)) if reference_image else None
        payload = review_payload or _reference_review_payload(character_name, character_data)
        if turnaround_view != "back":
            prompt = _reference_identity_anchor("", character_data) + ", " + prompt
        for index in range(count):
            output_path = character_dir / f"{candidate_prefix}_{index + 1:02d}.png"
            seed = int(hashlib.sha256(
                f"{character_name}:{candidate_prefix}:{index}:{json.dumps(character_data, ensure_ascii=False, sort_keys=True)}".encode()
            ).hexdigest()[:8], 16)
            try:
                result_path = self.comfyui.generate_image(
                    prompt=prompt,
                    negative_prompt=negative_prompt,
                    width=1024,
                    height=1024,
                    steps=min(max(settings.GENERATION_STEPS, 28) + index * 4, 48),
                    cfg_scale=settings.GENERATION_CFG,
                    seed=seed,
                    output_path=str(output_path),
                    reference_image=reference_image,
                    use_ipadapter=bool(reference_image),
                    ipadapter_weight=(
                        0.45 if turnaround_view in {"three_quarter_left", "three_quarter_right", "side", "back"}
                        else None
                    ),
                )
            except (ComfyUIWaitTimeout, ComfyUIRecoverableWaitTimeout):
                raise
            except (ComfyUIError, OSError) as exc:
                release_generation_resources(self.comfyui)
                candidates.append({"index": index + 1, "status": "error", "average": 0,
                                   "path": str(output_path), "error": str(exc), "stage": "generation"})
                continue
            release_generation_resources(self.comfyui)
            report = selector.review_candidate(
                index + 1,
                result_path,
                payload,
                prompt,
                reference_image,
            )
            if turnaround_view:
                attach_turnaround_quality_gate(
                    report,
                    turnaround_view,
                    character_data,
                    settings.GENERATION_TURNAROUND_FEATURE_MIN_SCORE,
                )
            report["path"] = result_path
            report["scene"] = payload
            report["request"] = {
                "seed": seed,
                "steps": min(max(settings.GENERATION_STEPS, 28) + index * 4, 48),
                "cfg_scale": settings.GENERATION_CFG,
                "quality_budget": quality_budget.as_dict(),
                "reference_image": reference_image,
                "reference_sha256": reference_sha256,
                "use_ipadapter": bool(reference_image),
            }
            if turnaround_view:
                report["request"]["turnaround_view"] = turnaround_view
            if generation_context:
                report["request"].update(generation_context)
            candidates.append(report)
        report_path = character_dir / report_name
        selection = selector.select_best(
            candidates,
            final_path,
            report_path,
            min_average=settings.GENERATION_IMAGE_MIN_SCORE,
            require_vlm=settings.GENERATION_REQUIRE_IMAGE_REVIEW,
        )
        if turnaround_view:
            selected = _selected_turnaround_candidate(selection, turnaround_view)
            selection["turnaround_view"] = turnaround_view
            turnaround_gate = selected.get("turnaround_gate")
            if not isinstance(turnaround_gate, dict):
                raise ReviewError(
                    f"Turnaround {turnaround_view} quality report is missing the turnaround gate; "
                    "the candidate cannot be promoted"
                )
            request = selected.get("request")
            if request is not None and not isinstance(request, dict):
                raise ReviewError(
                    f"Turnaround {turnaround_view} quality report has an invalid request payload"
                )
            selection["turnaround_gate"] = turnaround_gate
            selection["turnaround_contract"] = (request or {}).get("turnaround_contract", {})
            write_report(report_path, selection)
            if turnaround_gate.get("status") != "passed":
                missing = turnaround_gate.get("missing")
                low = turnaround_gate.get("low")
                failed_features = missing if isinstance(missing, list) and missing else (
                    list(low) if isinstance(low, dict) else []
                )
                raise ReviewError(
                    f"Turnaround {turnaround_view} feature gate failed: "
                    + (", ".join(str(item) for item in failed_features) or "quality score below threshold")
                )
        selection["requested_candidate_count"] = count
        selection["quality_budget"] = quality_budget.as_dict()
        write_report(report_path, selection)
        return {
            "reference_image_path": str(final_path),
            "candidate_images": [candidate["path"] for candidate in candidates],
            "quality_report": selection,
        }


    def _turnaround_view_prompts(self, reference_prompts: Dict, character_data: Dict) -> Dict[str, Dict[str, str]]:
        negative = next(
            (item.get("negative") for item in reference_prompts.values() if isinstance(item, dict) and item.get("negative")),
            "blurry, deformed, bad anatomy, text, watermark, extra limbs, changed outfit",
        )
        appearance = (
            f"{character_data.get('age', 25)} year old {character_data.get('ethnicity', 'East Asian')} "
            f"{character_data.get('gender', 'person')}, {character_data.get('face_shape', 'oval face')}, "
            f"{character_data.get('hair', 'neat hair')}, {character_data.get('body_type', 'average build')}, "
            f"{character_data.get('outfit_details', 'consistent outfit')}"
        )
        hair_text = str(character_data.get("hair") or "").lower()
        hair_constraint = ""
        if "short" in hair_text:
            hair_constraint = (
                ", hard hairstyle constraint: cropped short hair above the jawline, ears visible, "
                "no bun, no ponytail, no shoulder-length hair, no long side locks"
            )
        identity = _reference_identity_anchor(str(character_data.get("name") or ""), character_data)
        base = (
            "production character turnaround sheet, photorealistic short-drama character reference, "
            "plain neutral background, consistent hairstyle and wardrobe, "
            f"{appearance}{hair_constraint}, identity anchor: {identity}"
        )
        prompts = {}
        prompt_map = {
            "front": {
                "prompt": (
                    "single subject, straight-on front view, head level, symmetrical eye line, shoulders square, "
                    f"{character_data.get('hair', '')}, {character_data.get('outfit_details', '')}, "
                    f"{base}, facing camera, readable face, arms relaxed"
                ) + _turnaround_prompt_suffix("front"),
                "negative": negative + ", profile, tilted head, uneven eyes, missing shoulders"
                + (", long hair, bun, ponytail, shoulder-length hair" if hair_constraint else ""),
            },
            "side": {
                "prompt": (
                    f"{base}, strict 90 degree side profile, head turned fully sideways, "
                    "only one eye visible, nose silhouette clearly separated, hair outline and outfit side seam visible"
                ) + _turnaround_prompt_suffix("side"),
                "negative": negative + ", long hair, bun, ponytail, shoulder-length hair, front-facing symmetrical portrait" if hair_constraint else negative + ", front-facing symmetrical portrait",
            },
            "back": {
                "prompt": (
                    "photorealistic character reference, viewed entirely from behind, "
                    f"{character_data.get('hair', '')}, {character_data.get('body_type', '')}, "
                    f"{character_data.get('outfit_details', '')}, hairstyle back shape, outfit back silhouette"
                ) + _turnaround_prompt_suffix("back"),
                "negative": negative + ", long hair, bun, ponytail, shoulder-length hair, front-facing symmetrical portrait" if hair_constraint else negative + ", front-facing symmetrical portrait",
            },
            "three_quarter_left": {
                "prompt": (
                    f"{base}, strict 45 degree left three-quarter view, head turned 45 degrees left, "
                    "left cheek foreshortened, nose bridge and left cheek contour clearly visible, "
                    "both eyes readable but not symmetrical, hairstyle volume readable, not a front view"
                ) + _turnaround_prompt_suffix("three_quarter_left"),
                "negative": negative + ", long hair, bun, ponytail, shoulder-length hair, front-facing symmetrical portrait" if hair_constraint else negative + ", front-facing symmetrical portrait",
            },
            "three_quarter_right": {
                "prompt": (
                    f"{base}, strict 45 degree right three-quarter view, head turned 45 degrees right, "
                    "right cheek foreshortened, nose bridge and right cheek contour clearly visible, "
                    "both eyes readable but not symmetrical, hairstyle volume readable, not a front view"
                ) + _turnaround_prompt_suffix("three_quarter_right"),
                "negative": negative + ", long hair, bun, ponytail, shoulder-length hair" if hair_constraint else negative,
            },
            "full_body": {
                "prompt": (
                    f"{base}, full-body front model-sheet view, head-to-toe visible, natural body proportions, "
                    "wardrobe hemline and shoes visible, face still readable"
                ) + _turnaround_prompt_suffix("full_body"),
                "negative": negative,
            },
            "expression_neutral": {
                "prompt": (
                    f"{base}, front close-up face reference, relaxed neutral expression, even facial muscles, "
                    "sharp eyes and mouth landmarks"
                ) + _turnaround_prompt_suffix("expression_neutral"),
                "negative": negative,
            },
            "expression_intense": {
                "prompt": (
                    f"{base}, front close-up face reference, intense short-drama emotional expression, "
                    "controlled tears or anger allowed, facial identity unchanged"
                ) + _turnaround_prompt_suffix("expression_intense"),
                "negative": negative,
            },
        }
        for view in PRODUCTION_TURNAROUND_VIEWS:
            prompt_data = prompt_map[view]
            contract = _turnaround_sheet_contract(view, character_data)
            prompt_data["turnaround_contract"] = contract
            prompts[view] = prompt_data
        return prompts


def _selected_turnaround_candidate(selection: object, turnaround_view: str) -> Dict:
    """Fail closed when a selector result cannot identify its candidate."""
    if not isinstance(selection, dict):
        raise ReviewError(f"Turnaround {turnaround_view} selector returned an invalid result")
    best_index = selection.get("best_index")
    candidates = selection.get("candidates")
    if not isinstance(candidates, list):
        raise ReviewError(f"Turnaround {turnaround_view} selector result is missing candidates")
    for candidate in candidates:
        if isinstance(candidate, dict) and candidate.get("index") == best_index:
            return candidate
    raise ReviewError(
        f"Turnaround {turnaround_view} selector result does not contain the selected candidate "
        f"(index={best_index!r})"
    )


def _reference_identity_anchor(character_name: str, character_data: Dict) -> str:
    fields = [
        character_data.get("face_shape"),
        character_data.get("eyes"),
        character_data.get("eyebrows"),
        character_data.get("nose"),
        character_data.get("mouth"),
        character_data.get("jawline"),
        character_data.get("hair"),
        character_data.get("skin_tone"),
        character_data.get("distinctive_features"),
        character_data.get("outfit_details"),
    ]
    details = ", ".join(str(field).strip() for field in fields if str(field or "").strip())
    return f"{character_name}: {details}" if details and character_name else details or character_name


def _turnaround_sheet_contract(view: str, character_data: Dict) -> Dict:
    view_camera = {
        "front": "strict orthographic front camera, shoulders square to camera",
        "three_quarter_left": "strict 45 degree left three-quarter camera, not a front clone",
        "three_quarter_right": "strict 45 degree right three-quarter camera, not a front clone",
        "side": "strict 90 degree side profile camera, no three-quarter rotation",
        "back": "strict orthographic rear camera, no face visible",
        "full_body": "front full-body model-sheet camera, head-to-toe visible",
        "expression_neutral": "front close-up expression camera, neutral relaxed face",
        "expression_intense": "front close-up expression camera, emotional short-drama face",
    }
    category = {
        "front": "identity_angle",
        "three_quarter_left": "identity_angle",
        "three_quarter_right": "identity_angle",
        "side": "identity_angle",
        "back": "identity_angle",
        "full_body": "body_scale",
        "expression_neutral": "expression_reference",
        "expression_intense": "expression_reference",
    }[view]
    return {
        "view": view,
        "category": category,
        "layout": "single character on a neutral production sheet, centered on the same scale",
        "camera": view_camera[view],
        "pose": "head and shoulders expression portrait, no body pose" if category == "expression_reference" else "neutral A-pose or relaxed straight pose, feet visible, no dramatic action",
        "background": "plain light gray studio background, no props, no text, no watermark",
        "scale": "match face scale and lens distance across expression references" if category == "expression_reference" else "match height, lens distance, and body proportions across production character-sheet views",
        "expected_features": turnaround_expected_features(view, character_data),
    }


def _turnaround_prompt_suffix(view: str) -> str:
    suffix = {
        "front": "strict front turnaround view, no dramatic pose, no camera tilt",
        "three_quarter_left": "strict left 45 degree three-quarter view, no front clone, no side clone",
        "three_quarter_right": "strict right 45 degree three-quarter view, no front clone, no side clone",
        "side": "90 degree side view, full body, neutral pose, no three-quarter angle",
        "back": "strict rear turnaround view, no face visible, neutral pose",
        "full_body": "full-body head-to-toe model sheet, shoes visible, same character scale",
        "expression_neutral": "neutral expression face sheet, close-up, relaxed mouth and eyes",
        "expression_intense": "intense short-drama expression sheet, close-up, same facial geometry",
    }[view]
    if view.startswith("expression_"):
        return f", {suffix}, head and shoulders portrait, face fills the frame, plain light gray background, no text, no watermark"
    return (
        f", {suffix}, production model sheet, full body head-to-toe visible, "
        "same scale as other views, centered neutral standing pose, plain light gray background, "
        "no props, no text, no watermark"
    )


def _reference_review_payload(character_name: str, character_data: Dict) -> Dict:
    anchor = _reference_identity_anchor(character_name, character_data)
    return {
        "scene_number": 1,
        "visual_description": "front-facing character reference portrait",
        "character_name": character_name,
        "identity": character_data,
        "visible_characters": [{"name": character_name, "appearance": anchor}],
        "reference_requirements": [
            "front-facing readable face",
            "distinctive facial traits visible",
            "stable hairstyle and wardrobe anchor",
            "mobile short-drama commercial portrait quality",
        ],
    }


def _turnaround_review_payload(character_name: str, character_data: Dict, view: str) -> Dict:
    payload = _reference_review_payload(character_name, character_data)
    requirements = {
        "front": [
            "strict front view",
            "face and outfit front readable",
            "neutral pose suitable for identity reference",
        ],
        "three_quarter_left": [
            "strict left 45 degree three-quarter view",
            "not a duplicated front view",
            "nose bridge and left cheek contour readable",
        ],
        "three_quarter_right": [
            "strict right 45 degree three-quarter view",
            "not a duplicated front view",
            "nose bridge and right cheek contour readable",
        ],
        "side": [
            "strict side profile, not three-quarter",
            "nose silhouette and hair outline readable",
            "body proportion and outfit side seam visible",
        ],
        "back": [
            "strict back view",
            "hairstyle back shape and outfit back silhouette readable",
            "no face or accidental front-facing pose",
        ],
        "full_body": [
            "head-to-toe full-body reference",
            "body proportion and wardrobe hemline readable",
            "same scale as other model-sheet views",
        ],
        "expression_neutral": [
            "front close-up neutral expression",
            "facial landmarks readable",
            "identity unchanged from front reference",
        ],
        "expression_intense": [
            "front close-up intense short-drama expression",
            "emotion readable without face drift",
            "identity unchanged from front reference",
        ],
    }
    payload["visual_description"] = f"{view} character turnaround reference"
    payload["turnaround_view"] = view
    payload["turnaround_contract"] = _turnaround_sheet_contract(view, character_data)
    payload["reference_requirements"] = [
        "match the casting reference using identity traits visible at the requested angle",
        "stable hairstyle, body proportions and wardrobe",
        "clean production character-sheet quality",
    ] + requirements[view]
    return payload


# 测试
if __name__ == "__main__":
    generator = CharacterReferenceAutoGenerator()
    
    # 测试生成单个角色参考图
    result = generator.generate_character_reference(
        character_name="李明",
        role="年轻企业家",
        personality="自信、果断、有魅力"
    )
    
    print("\n生成结果:")
    print(json.dumps(result, ensure_ascii=False, indent=2))
