"""
ComfyUI 服务（ComfyUIService）

负责调用 ComfyUI API 生成图像，管理工作流配置，
实现重试逻辑和错误处理
"""

import copy
import json
import math
import mimetypes
import re
import secrets
import time
import tempfile
import uuid
from typing import Any, Optional, Dict, List
from pathlib import Path

import httpx

from src.utils.logger import logger
from src.config import settings
from src.services import ltx_union, motion_tracks, union_reference
from src.services.workflow_manager import WorkflowManager
from src.models.workflow_config import WorkflowType
from src.services.image_workflow_graph import ImageWorkflowGraph, ImageWorkflowGraphError, stage_seed
from src.services.parameter_optimizer import (
    get_parameter_optimizer,
    SceneType,
    QualityMode
)
from src.services.prompt_optimizer import (
    get_prompt_optimizer,
    OptimizationMode
)
from src.services.video_workflow_binding import (
    VideoWorkflowBindingError,
    apply_video_workflow_bindings,
    binding_has_control,
    load_video_workflow_bindings,
    validate_video_workflow_bindings,
)
from src.services.local_video_model_profile import inspect_local_video_workflow


COMFYUI_MODEL_ASSET_INPUTS = frozenset({
    "ckpt_name", "checkpoint_name", "lora_name", "clip_name", "clip_name1", "clip_name2",
    "unet_name", "vae_name", "control_net_name", "controlnet_name",
    "model_name", "diffusion_model", "style_model_name",
    "ipadapter_file", "ipadapter_name", "image_encoder_name",
    "vision_model_name", "text_encoder_name",
})


class ComfyUIError(Exception):
    """ComfyUI 服务错误"""
    pass


class ComfyUIWaitTimeout(ComfyUIError):
    """The server may still be generating; do not submit the same shot again."""

    def __init__(self, message: str, *, prompt_id: str | None = None, client_id: str | None = None):
        super().__init__(message)
        self.prompt_id = prompt_id
        self.client_id = client_id


class ComfyUIRecoverableWaitTimeout(ComfyUIError):
    """Observation exceeded the local wait budget and may be resumed safely.

    This is deliberately not a ``ComfyUIWaitTimeout``: Celery may retry this
    case, and the persisted ``.job.json`` prompt id prevents a duplicate GPU
    submission when the service comes back.
    """

    def __init__(self, message: str, *, prompt_id: str | None = None):
        super().__init__(message)
        self.prompt_id = prompt_id


class ComfyUIService:
    """ComfyUI 服务（Stable Diffusion 图像生成）"""
    _MODEL_ASSET_INPUTS = COMFYUI_MODEL_ASSET_INPUTS
    
    def __init__(
        self,
        base_url: Optional[str] = None,
        workflow_path: Optional[str] = None,
        timeout: Optional[int] = None,
        max_retries: int = 3
    ):
        """
        初始化 ComfyUI 服务
        
        Args:
            base_url: ComfyUI 服务地址（默认从环境变量读取）
            workflow_path: 工作流配置文件路径（默认从环境变量读取，已弃用，使用 WorkflowManager）
            timeout: 请求超时时间（秒，默认 300）
            max_retries: 最大重试次数（默认 3）
        """
        self.base_url = (base_url or settings.COMFYUI_BASE_URL).rstrip("/")
        self.timeout = timeout if timeout is not None else settings.COMFYUI_TIMEOUT
        self.max_retries = max(1, int(max_retries))
        
        # HTTP 客户端（禁用代理，直接连接本地服务）
        # httpx 0.24+ 版本使用 trust_env=False 来忽略环境变量中的代理设置
        self.client = httpx.Client(timeout=self.timeout, trust_env=False)
        
        # 使用 WorkflowManager 管理工作流配置
        self.workflow_manager = WorkflowManager()
        self.workflow_path = workflow_path or settings.COMFYUI_WORKFLOW_PATH
        self.default_workflow_type = WorkflowType(settings.COMFYUI_DEFAULT_WORKFLOW_TYPE)
        
        # 初始化参数优化器
        self.parameter_optimizer = get_parameter_optimizer()
        
        # 初始化提示词优化器
        self.prompt_optimizer = get_prompt_optimizer()
        
        # 当前工作流类型（用于向后兼容）
        self.current_workflow_type: Optional[WorkflowType] = None
        
        # 加载默认工作流配置
        try:
            self.workflow_manager.load_workflow(
                workflow_path=self.workflow_path,
                workflow_type=None if self.workflow_path else self.default_workflow_type,
                allow_fallback=False,
            )
            self.current_workflow_type = (
                self.workflow_manager.get_current_workflow_type()
                or (self.default_workflow_type if workflow_path is None else None)
            )
            logger.info(f"ComfyUI 服务初始化完成: {self.base_url}")
        except Exception as e:
            raise ComfyUIError(f"加载工作流配置失败: {e}") from e
    
    def load_workflow(self, workflow_type: Optional[WorkflowType] = None):
        """
        加载工作流配置文件（使用 WorkflowManager）
        
        Args:
            workflow_type: 工作流类型（WorkflowType 枚举）
            
        Raises:
            ComfyUIError: 如果配置文件格式错误
        """
        try:
            if workflow_type is None:
                # 如果没有指定类型，使用当前类型或默认类型
                workflow_type = self.current_workflow_type or WorkflowType.BASIC

            if (
                self.current_workflow_type == workflow_type
                and self.workflow_manager.current_workflow is not None
            ):
                return self.workflow_manager.current_workflow
            
            # 使用 WorkflowManager 加载工作流
            config = self.workflow_manager.switch_workflow(workflow_type)
            
            self.current_workflow_type = workflow_type
            logger.info(f"工作流配置加载成功: {config.workflow.name} (类型: {workflow_type})")
            
        except Exception as e:
            error_msg = f"加载工作流配置失败: {e}"
            logger.error(error_msg)
            raise ComfyUIError(error_msg) from e
    
    def switch_workflow(self, workflow_type: WorkflowType):
        """
        切换工作流类型
        
        Args:
            workflow_type: 目标工作流类型
            
        Raises:
            ComfyUIError: 如果切换失败
        """
        try:
            config = self.workflow_manager.switch_workflow(workflow_type)
            self.current_workflow_type = workflow_type
            logger.info(f"工作流切换成功: {config.workflow.name}")
        except Exception as e:
            error_msg = f"切换工作流失败: {e}"
            logger.error(error_msg)
            raise ComfyUIError(error_msg) from e
    
    def check_status(self) -> bool:
        """
        检查 ComfyUI 服务可用性
        
        Returns:
            服务是否可用
        """
        try:
            response = self.client.get(f"{self.base_url}/system_stats")
            
            if response.status_code == 200:
                logger.info("ComfyUI 服务可用")
                return True
            else:
                logger.warning(f"ComfyUI 服务响应异常: {response.status_code}")
                return False
                
        except Exception as e:
            logger.error(f"ComfyUI 服务不可用: {e}")
            return False

    def _resolve_video_workflow_path(self, path: Optional[str] = None) -> str:
        """Resolve explicit or legacy model-specific local video workflow paths."""
        if path:
            return str(path)
        model = str(getattr(settings, "LOCAL_VIDEO_MODEL", "auto") or "auto").strip().lower()
        if model in {"ltx", "wan", "svd"}:
            setting_name = {
                "ltx": "COMFYUI_LTX_VIDEO_WORKFLOW_PATH",
                "wan": "COMFYUI_WAN_VIDEO_WORKFLOW_PATH",
                "svd": "COMFYUI_VIDEO_WORKFLOW_PATH",
            }[model]
            candidate = str(getattr(settings, setting_name, "") or "").strip()
            if candidate:
                return candidate
        return str(settings.COMFYUI_VIDEO_WORKFLOW_PATH or "").strip()

    def _workflow_models_available(self, workflow: Dict[str, Any]) -> bool:
        """Check that the local ComfyUI endpoint exposes workflow assets."""
        try:
            self.preflight(workflow)
            return True
        except Exception as exc:
            logger.warning("本地视频工作流模型预检失败: %s", exc)
            return False
    
    def generate_image(
        self,
        prompt: str,
        negative_prompt: Optional[str] = None,
        width: int = 1024,
        height: int = 1024,
        steps: int = 20,
        cfg_scale: float = 7.0,
        seed: int = -1,
        output_path: Optional[str] = None,
        reference_image: Optional[str] = None,  # 新增参数
        use_ipadapter: bool = True,  # 新增参数
        ipadapter_weight: Optional[float] = None,
        # 优化器相关参数
        scene_type: Optional[str] = None,  # 场景类型（portrait, landscape, action等）
        quality_mode: Optional[str] = None,  # 质量模式（fast, normal, high_quality, ultra）
        enable_prompt_optimization: bool = False,
        enable_parameter_optimization: bool = False,
        enable_realism: bool = False,  # 是否启用真实感模式
        gpu_vram_gb: Optional[int] = None,  # GPU 显存大小（GB）
        optimization_mode: Optional[str] = None,  # 提示词优化模式（quality, realism, artistic, balanced）
        character_references: Optional[List[Dict]] = None,
        spatial_plan: Optional[Dict] = None,
        spatial_control_references: Optional[Dict] = None,
        spatial_asset_pack: Optional[Dict] = None,
    ) -> str:
        """
        生成图像
        
        Args:
            prompt: 正面提示词
            negative_prompt: 负面提示词（可选，使用默认值）
            width: 图像宽度（默认 1024）
            height: 图像高度（默认 1024）
            steps: 采样步数（默认 20）
            cfg_scale: CFG 强度（默认 7.0）
            seed: 随机种子（-1 表示随机，默认 -1）
            output_path: 输出文件路径（可选）
            reference_image: 参考图像路径（用于 IP-Adapter 角色一致性）
            use_ipadapter: 是否使用 IP-Adapter（默认 True）
            scene_type: 场景类型（portrait, landscape, action等，用于参数优化）
            quality_mode: 质量模式（fast, normal, high_quality, ultra，用于参数优化）
            enable_prompt_optimization: 是否启用提示词优化（默认 True）
            enable_parameter_optimization: 是否启用参数优化（默认 True）
            enable_realism: 是否启用真实感模式（默认 False）
            gpu_vram_gb: GPU 显存大小（GB，用于分辨率优化）
            optimization_mode: 提示词优化模式（quality, realism, artistic, balanced）
            
        Returns:
            生成的图像文件路径
            
        Raises:
            ComfyUIError: 如果生成失败
        """
        if not prompt or len(prompt.strip()) == 0:
            raise ValueError("提示词不能为空")
        if width <= 0 or height <= 0 or width % 8 or height % 8:
            raise ValueError("Image dimensions must be positive multiples of eight")

        # Choose the graph before reading its defaults. Never swap model families implicitly.
        multiple_references = bool(character_references and len(character_references) > 1)
        if multiple_references or (reference_image and use_ipadapter):
            base = self.workflow_manager.load_workflow(
                workflow_path=self.workflow_path,
                workflow_type=None if self.workflow_path else self.default_workflow_type,
                allow_fallback=False,
            )
            checkpoints = {n.inputs["ckpt_name"] for n in base.nodes.values() if n.class_type == "CheckpointLoaderSimple"}
            reference_path = (
                settings.COMFYUI_MULTI_REFERENCE_WORKFLOW_PATH if multiple_references
                else settings.COMFYUI_REFERENCE_WORKFLOW_PATH
            )
            if not reference_path:
                setting = "COMFYUI_MULTI_REFERENCE_WORKFLOW_PATH" if multiple_references else "COMFYUI_REFERENCE_WORKFLOW_PATH"
                raise ComfyUIError(f"Configure {setting} for the selected model family")
            reference = self.workflow_manager.load_workflow(workflow_path=reference_path, allow_fallback=False)
            reference_checkpoints = {n.inputs["ckpt_name"] for n in reference.nodes.values() if n.class_type == "CheckpointLoaderSimple"}
            if checkpoints != reference_checkpoints:
                raise ComfyUIError("Reference and text workflows must use the same checkpoint")
            self.current_workflow_type = WorkflowType.IPADAPTER
        else:
            self.workflow_manager.load_workflow(
                workflow_path=self.workflow_path,
                workflow_type=None if self.workflow_path else self.default_workflow_type,
                allow_fallback=False,
            )
            self.current_workflow_type = None if self.workflow_path else self.default_workflow_type
        
        # 保存原始提示词
        original_prompt = prompt
        
        # ==================== 提示词优化 ====================
        if enable_prompt_optimization:
            try:
                # 根据场景类型和真实感模式优化提示词
                if scene_type:
                    optimized_result = self.prompt_optimizer.optimize_for_scene(
                        prompt=prompt,
                        scene_type=scene_type,
                        enable_realism=enable_realism
                    )
                else:
                    # 使用指定的优化模式或默认模式
                    if optimization_mode:
                        mode = OptimizationMode(optimization_mode)
                    elif enable_realism:
                        mode = OptimizationMode.REALISM
                    else:
                        mode = OptimizationMode.BALANCED
                    
                    optimized_result = self.prompt_optimizer.optimize(
                        prompt=prompt,
                        mode=mode
                    )
                
                # 使用优化后的提示词
                prompt = optimized_result.positive_prompt
                
                # 如果没有提供负面提示词，使用优化后的负面提示词
                if not negative_prompt:
                    negative_prompt = optimized_result.negative_prompt
                
                logger.info(f"提示词优化完成 - 模式: {optimized_result.optimization_mode}, 单词数: {optimized_result.word_count}")
                logger.debug(f"原始提示词: {original_prompt}")
                logger.debug(f"优化后提示词: {prompt}")
                
            except Exception as e:
                logger.warning(f"提示词优化失败，使用原始提示词: {e}")
                prompt = original_prompt
        
        # 使用默认负面提示词（如果仍然没有）
        if negative_prompt is None:
            workflow_config = self.workflow_manager.get_current_workflow()
            if workflow_config:
                negative_prompt = workflow_config.negative_prompt.default or next((
                    str(node.inputs.get("text", "")) for name, node in workflow_config.nodes.items()
                    if "negative" in name and node.class_type == "CLIPTextEncode"
                ), "")
            else:
                negative_prompt = ""
        
        # ==================== 参数优化 ====================
        if enable_parameter_optimization:
            try:
                # 转换场景类型和质量模式
                scene_type_enum = None
                if scene_type:
                    try:
                        scene_type_enum = SceneType(scene_type.lower())
                    except ValueError:
                        logger.warning(f"无效的场景类型: {scene_type}，使用默认值")
                
                quality_mode_enum = None
                if quality_mode:
                    try:
                        quality_mode_enum = QualityMode(quality_mode.lower())
                    except ValueError:
                        logger.warning(f"无效的质量模式: {quality_mode}，使用默认值")
                
                custom_params = {"cfg_scale": cfg_scale}
                if quality_mode_enum not in {QualityMode.HIGH_QUALITY, QualityMode.ULTRA}:
                    custom_params["steps"] = steps

                # 优化参数
                optimized_params = self.parameter_optimizer.optimize(
                    scene_type=scene_type_enum,
                    quality_mode=quality_mode_enum,
                    has_reference_image=(reference_image is not None),
                    gpu_vram_gb=gpu_vram_gb,
                    base_width=width,
                    base_height=height,
                    custom_params=custom_params
                )
                
                # 应用优化后的参数。高质量模式允许优化器把采样步数抬高，
                # 但保留任务层返修已经提高过的更强参数。
                optimized_steps = optimized_params.steps
                if quality_mode_enum in {QualityMode.HIGH_QUALITY, QualityMode.ULTRA}:
                    steps = max(steps, optimized_steps)
                else:
                    steps = optimized_steps
                cfg_scale = optimized_params.cfg_scale
                width = optimized_params.width
                height = optimized_params.height
                
                logger.info(f"参数优化完成 - steps: {steps}, cfg: {cfg_scale}, 分辨率: {width}x{height}")
                logger.debug(f"优化决策: {optimized_params.decision_reasons}")
                
            except Exception as e:
                logger.warning(f"参数优化失败，使用原始参数: {e}")
        
        # 生成随机种子
        if seed == -1:
            seed = int(time.time() * 1000) % (2**32)
        
        logger.info(f"开始生成图像: {width}x{height}, steps={steps}, cfg={cfg_scale}, workflow={self.current_workflow_type}")
        logger.debug(f"提示词: {prompt[:100]}...")
        
        # 构建工作流
        workflow = self._build_workflow(
            prompt=prompt,
            negative_prompt=negative_prompt,
            width=width,
            height=height,
            steps=steps,
            cfg_scale=cfg_scale,
            seed=seed,
            reference_image=reference_image,
            use_ipadapter=use_ipadapter,
            ipadapter_weight=ipadapter_weight,
            character_references=character_references,
            spatial_plan=spatial_plan,
            spatial_control_references=spatial_control_references,
            spatial_asset_pack=spatial_asset_pack,
        )
        
        # Only pre-connection failures and artifact downloads are safe to retry.
        self.preflight(workflow)
        if output_path:
            artifact = Path(output_path).with_suffix(".workflow.json")
            artifact.parent.mkdir(parents=True, exist_ok=True)
            artifact.write_text(json.dumps(workflow, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            image_path = self._submit_and_wait(workflow, output_path)
            logger.info(f"图像生成成功: {image_path}")
            return image_path
        except ComfyUIWaitTimeout:
            raise
        except ComfyUIError as exc:
            if "No face detected" in str(exc) and reference_image:
                raise ComfyUIError("Reference face was not detected; select another reference image") from exc
            raise
    
    def _build_workflow(
        self,
        prompt: str,
        negative_prompt: str,
        width: int,
        height: int,
        steps: int,
        cfg_scale: float,
        seed: int,
        reference_image: Optional[str] = None,
        use_ipadapter: bool = True,
        ipadapter_weight: Optional[float] = None,
        character_references: Optional[List[Dict]] = None,
        spatial_plan: Optional[Dict] = None,
        spatial_control_references: Optional[Dict] = None,
        spatial_asset_pack: Optional[Dict] = None,
    ) -> Dict:
        """
        构建 ComfyUI 工作流
        
        Args:
            prompt: 正面提示词
            negative_prompt: 负面提示词
            width: 图像宽度
            height: 图像高度
            steps: 采样步数
            cfg_scale: CFG 强度
            seed: 随机种子
            reference_image: 参考图像路径（用于 IP-Adapter）
            use_ipadapter: 是否使用 IP-Adapter
            
        Returns:
            工作流字典（ComfyUI API 格式）
        """
        # 从 WorkflowManager 获取当前工作流配置
        workflow_config = self.workflow_manager.get_current_workflow()
        if not workflow_config:
            raise ComfyUIError("未加载工作流配置")
        
        # 深拷贝工作流配置的节点
        workflow_nodes = {
            name: {
                "class_type": node.class_type,
                "inputs": json.loads(json.dumps(node.inputs))
            }
            for name, node in workflow_config.nodes.items()
        }
        
        # 将节点名称映射转换为 ComfyUI API 需要的数字 ID 格式
        node_name_to_id = {name: str(idx + 1) for idx, name in enumerate(workflow_nodes.keys())}
        workflow_api = {}
        
        for node_name, node_data in workflow_nodes.items():
            node_id = node_name_to_id[node_name]
            workflow_api[node_id] = {
                "class_type": node_data["class_type"],
                "inputs": {}
            }
            
            # 转换输入参数
            for input_key, input_value in node_data["inputs"].items():
                if isinstance(input_value, list) and len(input_value) == 2:
                    # 这是节点引用 [node_name, output_index]
                    ref_node_name, output_idx = input_value
                    if ref_node_name in node_name_to_id:
                        # 转换为 [node_id, output_index]
                        workflow_api[node_id]["inputs"][input_key] = [
                            node_name_to_id[ref_node_name],
                            output_idx
                        ]
                    else:
                        workflow_api[node_id]["inputs"][input_key] = input_value
                else:
                    workflow_api[node_id]["inputs"][input_key] = input_value
        
        workflow = self._replace_workflow_placeholders(workflow_api, {
            "spatial_plan_json": json.dumps(spatial_plan or {}, ensure_ascii=False, sort_keys=True),
            "spatial_control_references_json": json.dumps(
                spatial_control_references or {}, ensure_ascii=False, sort_keys=True,
            ),
            "spatial_asset_pack_json": json.dumps(spatial_asset_pack or {}, ensure_ascii=False, sort_keys=True),
            "spatial_scene_contract_hash": str((spatial_asset_pack or {}).get("scene_contract_hash") or ""),
        })
        
        graph = ImageWorkflowGraph(workflow)
        configured_output = workflow_config.parameters.default.get("output_node")
        if configured_output and configured_output not in node_name_to_id:
            raise ComfyUIError(f"Unknown configured output_node: {configured_output}")
        try:
            save_image_id = graph.output_node(node_name_to_id.get(configured_output))
            ksampler_id = graph.base_sampler(save_image_id)
            active = graph.ancestors(save_image_id)
            if getattr(settings, "FACE_DETAILER_ENABLED", False) and not any(
                workflow[node_id]["class_type"] == "FaceDetailer" for node_id in active
            ):
                raise ComfyUIError(
                    "FACE_DETAILER_ENABLED=true, but the selected workflow has no FaceDetailer node; "
                    "select a face-detailer workflow or disable the option"
                )
            positive_nodes: set[str] = set()
            negative_nodes: set[str] = set()
            for node_id in active:
                node = workflow[node_id]
                if node["class_type"] in {"KSampler", "FaceDetailer"}:
                    positive_nodes.update(graph.prompt_nodes(node_id, "positive"))
                    negative_nodes.update(graph.prompt_nodes(node_id, "negative"))
            if positive_nodes & negative_nodes:
                raise ImageWorkflowGraphError("Positive and negative conditioning share a text node")
            for nodes, value in ((positive_nodes, prompt), (negative_nodes, negative_prompt)):
                for node_id in nodes:
                    workflow[node_id]["inputs"]["text"] = value
            face_detailer_overrides = {
                "guide_size": getattr(settings, "FACE_DETAILER_GUIDE_SIZE", None),
                "max_size": getattr(settings, "FACE_DETAILER_MAX_SIZE", None),
                "steps": getattr(settings, "FACE_DETAILER_STEPS", None),
                "cfg": getattr(settings, "FACE_DETAILER_CFG", None),
                "sampler_name": getattr(settings, "FACE_DETAILER_SAMPLER", None),
                "scheduler": getattr(settings, "FACE_DETAILER_SCHEDULER", None),
                "denoise": getattr(settings, "FACE_DETAILER_DENOISE", None),
            }
            for node_name, node_id in node_name_to_id.items():
                if node_id not in active:
                    continue
                node = workflow[node_id]
                if node["class_type"] == "EmptyLatentImage":
                    node["inputs"].update({"width": width, "height": height, "batch_size": 1})
                if node["class_type"] in {"KSampler", "FaceDetailer"}:
                    node["inputs"]["seed"] = seed if node_id == ksampler_id else stage_seed(seed, node_name)
                if node["class_type"] == "FaceDetailer":
                    node["inputs"].update({
                        key: value for key, value in face_detailer_overrides.items()
                        if value is not None
                    })
                    # Preserve the workflow's dedicated hand detector. Global
                    # face tuning only applies to face/eye repair stages.
                    target = (
                        str(getattr(settings, "FACE_DETAILER_TARGET", "") or "").strip()
                        if "hand" not in node_name.lower() else ""
                    )
                    detector_id = graph.link(node["inputs"].get("bbox_detector"))
                    detector = workflow.get(detector_id) if detector_id else None
                    if target and detector and detector["class_type"] == "CLIPSegDetectorProvider":
                        detector["inputs"]["text"] = target
            workflow[ksampler_id]["inputs"].update({"steps": steps, "cfg": cfg_scale})
            sampling_stages = {
                node_id for node_id in active
                if workflow[node_id]["class_type"] in {"KSampler", "FaceDetailer"}
            }
            if character_references and len(character_references) > 1:
                self._bind_regional_references(
                    workflow, graph, ksampler_id, node_name_to_id,
                    workflow_config.parameters.default.get("reference_slots"),
                    character_references, width, height, sampling_stages,
                )
            elif use_ipadapter and reference_image:
                adapter_id, loader_id = graph.reference_binding(ksampler_id)
                graph.require_identity_stages(sampling_stages, {adapter_id})
                workflow[loader_id]["inputs"]["image"] = self._upload_reference_image(reference_image)
                weight = ipadapter_weight
                if weight is None:
                    weight = workflow_config.parameters.default.get("ipadapter_weight")
                if weight is None:
                    weight = getattr(settings, "FACEID_WEIGHT", None)
                if weight is not None:
                    workflow[adapter_id]["inputs"]["weight"] = weight
                if ipadapter_weight is None:
                    from src.services.screen_direction import adjust_screen_reference
                    adjust_screen_reference(prompt, workflow[adapter_id])
            workflow[save_image_id]["inputs"]["filename_prefix"] = f"short_drama_{uuid.uuid4().hex[:8]}"
        except ImageWorkflowGraphError as exc:
            raise ComfyUIError(str(exc)) from exc
        
        return workflow

    def _bind_regional_references(
        self, workflow, graph, sampler_id, mapping, slots, references, width, height, sampling_stages,
    ) -> None:
        if not isinstance(slots, list) or len(slots) != len(references):
            raise ComfyUIError("Regional workflow reference_slots must match the visible character count")
        active = graph.model_ancestors(sampler_id)
        bound_adapters = set()
        bound_loaders = set()
        bindings = []
        regions = []
        for index, (slot, reference) in enumerate(zip(slots, references)):
            if not isinstance(slot, dict) or not isinstance(reference, dict) or not reference.get("path"):
                raise ComfyUIError(f"Missing regional character reference at slot {index}")
            adapter_id = mapping.get(slot.get("adapter"))
            image_id = mapping.get(slot.get("image"))
            mask_id = mapping.get(slot.get("mask"))
            if adapter_id not in active or adapter_id in bound_adapters:
                raise ComfyUIError("Regional identity adapters must be unique and connected to the sampler")
            adapter = workflow[adapter_id]
            if adapter["class_type"] not in {"IPAdapterFaceID", "IPAdapterAdvanced"}:
                raise ComfyUIError("Regional adapter must support IPAdapter attention masks")
            image_link = graph.link(adapter["inputs"].get("image"))
            mask_link = graph.link(adapter["inputs"].get("attn_mask"))
            if image_id != image_link or not mask_link:
                raise ComfyUIError("Regional reference or attention mask is not connected to its adapter")
            mask_node = workflow[mask_link]
            if mask_node["class_type"] != "ImageToMask" or mask_node["inputs"].get("channel") != "red":
                raise ComfyUIError("Regional mask must use ImageToMask with the red channel")
            if mask_id != graph.link(mask_node["inputs"].get("image")):
                raise ComfyUIError("Regional mask loader is not connected to ImageToMask")
            for loader in (image_id, mask_id):
                if loader in bound_loaders or loader not in workflow or workflow[loader]["class_type"] != "LoadImage":
                    raise ComfyUIError("Regional references and masks need distinct LoadImage nodes")
                bound_loaders.add(loader)
            region = slot.get("region")
            self._region_pixel_bounds(width, height, region)
            if any(min(region[2], other[2]) > max(region[0], other[0])
                   and min(region[3], other[3]) > max(region[1], other[1]) for other in regions):
                raise ComfyUIError("Regional identity masks overlap; use separate character regions")
            regions.append(region)
            bound_adapters.add(adapter_id)
            bindings.append((image_id, mask_id, reference["path"], region))
        active_adapters = {node_id for node_id in active
                           if workflow[node_id]["class_type"] in {"IPAdapterFaceID", "IPAdapterAdvanced"}}
        if active_adapters != bound_adapters:
            raise ComfyUIError("Every active identity adapter needs an explicit regional reference slot")
        graph.require_identity_stages(sampling_stages, bound_adapters)
        for image_id, mask_id, reference_path, region in bindings:
            workflow[image_id]["inputs"]["image"] = self._upload_reference_image(str(reference_path))
            workflow[mask_id]["inputs"]["image"] = self._upload_region_mask(width, height, region)

    def repair_image(
        self,
        source_image: str,
        *,
        output_path: str,
        prompt: str,
        negative_prompt: str,
        repair_target: str,
        denoise: float | None = None,
        steps: int | None = None,
        cfg_scale: float | None = None,
        seed: int = 0,
        workflow_path: str | None = None,
    ) -> str:
        """Repair detected regions in an accepted image without redrawing its base frame."""
        source = Path(source_image)
        if not source.is_file():
            raise ComfyUIError(f"Repair source image does not exist: {source}")
        target = str(repair_target or "").strip()
        if not target:
            raise ComfyUIError("Image repair requires a non-empty repair_target")
        denoise = (
            settings.GENERATION_IMAGE_REPAIR_DEFAULT_DENOISE
            if denoise is None else float(denoise)
        )
        steps = (
            settings.GENERATION_IMAGE_REPAIR_DEFAULT_STEPS
            if steps is None else int(steps)
        )
        cfg_scale = (
            settings.GENERATION_IMAGE_REPAIR_DEFAULT_CFG
            if cfg_scale is None else float(cfg_scale)
        )
        if not 0.0 < denoise <= 0.6:
            raise ComfyUIError("Image repair denoise must be within (0, 0.6]")
        if steps < 1:
            raise ComfyUIError("Image repair steps must be positive")
        if cfg_scale <= 0:
            raise ComfyUIError("Image repair cfg_scale must be positive")

        configured_path = str(
            workflow_path or settings.COMFYUI_IMAGE_REPAIR_WORKFLOW_PATH or ""
        ).strip()
        if not configured_path:
            raise ComfyUIError("COMFYUI_IMAGE_REPAIR_WORKFLOW_PATH is not configured")
        path = Path(configured_path)
        if not path.is_file():
            raise ComfyUIError(f"Image repair workflow does not exist: {path}")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ComfyUIError(f"Cannot load image repair workflow: {exc}") from exc
        nodes = payload.get("nodes") if isinstance(payload, dict) else None
        if not isinstance(nodes, dict):
            nodes = payload
        if not isinstance(nodes, dict) or not nodes:
            raise ComfyUIError("Image repair workflow has no nodes")

        workflow, name_to_id = self._named_nodes_to_api_workflow(nodes)
        uploaded = self._upload_reference_image(str(source))
        output_prefix = f"aivedio_repair_{uuid.uuid4().hex[:8]}"
        workflow = self._replace_workflow_placeholders(workflow, {
            "input_image": uploaded,
            "prompt": prompt,
            "negative_prompt": negative_prompt,
            "repair_target": target,
            "denoise": denoise,
            "steps": steps,
            "cfg": cfg_scale,
            "seed": int(seed),
            "output_prefix": output_prefix,
        })
        configured_output = str(settings.COMFYUI_IMAGE_REPAIR_OUTPUT_NODE or "").strip()
        if not configured_output and isinstance(payload, dict):
            configured_output = str(
                ((payload.get("parameters") or {}).get("default") or {}).get("output_node") or ""
            ).strip()
        output_node = name_to_id.get(configured_output, configured_output) or None
        if output_node and output_node not in workflow:
            raise ComfyUIError(f"Configured image repair output node does not exist: {output_node}")
        if output_node is None:
            save_nodes = [
                node_id for node_id, node in workflow.items()
                if node.get("class_type") == "SaveImage"
            ]
            if len(save_nodes) != 1:
                raise ComfyUIError(
                    "Image repair graph must have one SaveImage node or configure "
                    "COMFYUI_IMAGE_REPAIR_OUTPUT_NODE"
                )
            output_node = save_nodes[0]
        if not any(
            node.get("class_type") == "LoadImage"
            and node.get("inputs", {}).get("image") == uploaded
            for node in workflow.values()
        ):
            raise ComfyUIError("Image repair workflow does not bind the accepted source image")
        self.preflight(workflow)
        artifact = Path(output_path).with_suffix(".workflow.json")
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text(json.dumps(workflow, ensure_ascii=False, indent=2), encoding="utf-8")
        return self._run_submitted_job(
            workflow,
            output_path,
            "image_repair",
            output_node,
            lambda result: self._get_generated_image(result, output_path, output_node),
        )

    def edit_image(
        self,
        source_image: str,
        *,
        output_path: str,
        instruction: str,
        negative_prompt: str = "identity drift, changed composition, changed camera, artifacts",
        reference_image: str | None = None,
        task: str = "semantic_edit",
        preferred_engine: str | None = None,
        denoise: float | None = None,
        steps: int | None = None,
        cfg_scale: float | None = None,
        seed: int = 0,
    ) -> dict[str, Any]:
        """Run a quantized semantic editor on one already-selected keyframe."""
        from src.services.image_edit_engine_router import (
            ImageEditEngineError,
            ImageEditEngineRouter,
        )

        source = Path(source_image)
        if not source.is_file():
            raise ComfyUIError(f"Image-edit source does not exist: {source}")
        instruction = str(instruction or "").strip()
        if not instruction:
            raise ComfyUIError("Image edit requires a non-empty instruction")
        registry = str(settings.COMFYUI_IMAGE_EDIT_ENGINE_REGISTRY_PATH or "").strip()
        if not settings.COMFYUI_IMAGE_EDIT_ENABLED or not registry:
            raise ComfyUIError("Quantized image editing is disabled or its registry is not configured")
        router = ImageEditEngineRouter(
            registry,
            vram_budget_gb=settings.LOCAL_IMAGE_EDIT_VRAM_BUDGET_GB,
            allow_cpu_offload=settings.LOCAL_IMAGE_EDIT_ALLOW_CPU_OFFLOAD,
        )
        try:
            route = router.select(
                task,
                preferred_engine or settings.COMFYUI_IMAGE_EDIT_ENGINE,
            )
        except ImageEditEngineError as exc:
            raise ComfyUIError(str(exc)) from exc
        try:
            payload = json.loads(Path(route.workflow_path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ComfyUIError(f"Cannot load image-edit workflow: {exc}") from exc
        nodes = payload.get("nodes") if isinstance(payload, dict) else None
        if not isinstance(nodes, dict) or not nodes:
            raise ComfyUIError("Image-edit workflow has no named nodes")
        workflow, name_to_id = self._named_nodes_to_api_workflow(nodes)
        uploaded = self._upload_reference_image(str(source))
        uploaded_reference = (
            self._upload_reference_image(str(reference_image))
            if reference_image and Path(reference_image).is_file()
            else uploaded
        )
        denoise = settings.GENERATION_IMAGE_EDIT_DEFAULT_DENOISE if denoise is None else float(denoise)
        steps = settings.GENERATION_IMAGE_EDIT_DEFAULT_STEPS if steps is None else int(steps)
        cfg_scale = settings.GENERATION_IMAGE_EDIT_DEFAULT_CFG if cfg_scale is None else float(cfg_scale)
        if not 0.0 < denoise <= 1.0 or steps < 1 or cfg_scale <= 0:
            raise ComfyUIError("Invalid semantic image-edit controls")
        output_prefix = f"aivedio_edit_{uuid.uuid4().hex[:8]}"
        workflow = self._replace_workflow_placeholders(workflow, {
            "input_image": uploaded,
            "reference_image": uploaded_reference,
            "edit_instruction": instruction,
            "prompt": instruction,
            "negative_prompt": str(negative_prompt or "identity drift, changed composition, changed camera, artifacts"),
            "denoise": denoise,
            "steps": steps,
            "cfg": cfg_scale,
            "seed": int(seed),
            "output_prefix": output_prefix,
        })
        output_node = name_to_id.get(route.output_node, route.output_node) or None
        if output_node not in workflow:
            raise ComfyUIError(f"Image-edit output node does not exist: {output_node}")
        if not any(
            node.get("class_type") == "LoadImage"
            and node.get("inputs", {}).get("image") == uploaded
            for node in workflow.values()
        ):
            raise ComfyUIError("Image-edit workflow does not bind the accepted source image")
        preflight = self.preflight(workflow)
        artifact = Path(output_path).with_suffix(".workflow.json")
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text(json.dumps(workflow, ensure_ascii=False, indent=2), encoding="utf-8")
        result_path = self._run_submitted_job(
            workflow,
            output_path,
            "image_edit",
            output_node,
            lambda result: self._get_generated_image(result, output_path, output_node),
        )
        return {
            "output_path": result_path,
            "route": route.as_dict(),
            "preflight": preflight,
            "task": task,
            "instruction": instruction,
        }

    @staticmethod
    def _named_nodes_to_api_workflow(nodes: Dict[str, Any]) -> tuple[Dict[str, Any], Dict[str, str]]:
        """Convert readable named-node JSON into the node-id graph expected by ComfyUI."""
        name_to_id = {name: str(index + 1) for index, name in enumerate(nodes)}
        workflow: Dict[str, Any] = {}
        for name, raw_node in nodes.items():
            if not isinstance(raw_node, dict) or not isinstance(raw_node.get("inputs"), dict):
                raise ComfyUIError(f"Invalid workflow node: {name}")
            node = copy.deepcopy(raw_node)
            for key, value in node["inputs"].items():
                if (
                    isinstance(value, list)
                    and len(value) == 2
                    and isinstance(value[0], str)
                    and value[0] in name_to_id
                ):
                    node["inputs"][key] = [name_to_id[value[0]], value[1]]
            workflow[name_to_id[name]] = node
        return workflow, name_to_id

    @staticmethod
    def _region_pixel_bounds(width: int, height: int, region) -> tuple[int, int, int, int]:
        import math

        if (
            not isinstance(region, list) or len(region) != 4
            or any(isinstance(value, bool) or not isinstance(value, (int, float))
                   or not math.isfinite(value) or not 0 <= value <= 1 for value in region)
            or region[0] >= region[2] or region[1] >= region[3]
        ):
            raise ComfyUIError("Regional mask requires normalized [left, top, right, bottom] bounds")
        left, top, right, bottom = (
            round(region[0] * width), round(region[1] * height),
            round(region[2] * width), round(region[3] * height),
        )
        if right <= left or bottom <= top:
            raise ComfyUIError("Regional mask has no pixels at the requested resolution")
        return left, top, right, bottom

    def _upload_region_mask(self, width: int, height: int, region) -> str:
        from PIL import Image, ImageDraw

        left, top, right, bottom = self._region_pixel_bounds(width, height, region)
        with tempfile.TemporaryDirectory(prefix="aivedio-mask-") as directory:
            path = Path(directory) / "region.png"
            mask = Image.new("RGB", (width, height), "black")
            ImageDraw.Draw(mask).rectangle((left, top, right - 1, bottom - 1), fill="white")
            mask.save(path)
            return self._upload_reference_image(str(path))
    
    def _upload_reference_image(self, reference_image: str) -> str:
        return self._upload_input_media(reference_image)

    def _upload_input_media(self, media_path: str) -> str:
        """Upload image/video/audio media into ComfyUI's input directory."""
        path = Path(media_path)
        if not path.is_file():
            raise ComfyUIError(f"Reference media does not exist: {path}")
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        with path.open("rb") as stream:
            response = self.client.post(
                f"{self.base_url}/upload/image",
                files={"image": (path.name, stream, content_type)},
                data={"type": "input", "overwrite": "false"},
            )
        response.raise_for_status()
        data = response.json()
        if not data.get("name"):
            raise ComfyUIError("ComfyUI media upload did not return an input name")
        return "/".join(part for part in (data.get("subfolder", ""), data["name"]) if part)

    def preflight(self, workflow: Dict) -> Dict[str, Any]:
        response = self.client.get(f"{self.base_url}/object_info", timeout=15)
        response.raise_for_status()
        info = response.json()
        errors = []
        checked_assets = []
        checked_nodes = []
        for node_id, node in workflow.items():
            if not isinstance(node, dict) or not isinstance(node.get("inputs"), dict):
                errors.append(f"invalid workflow node: {node_id}")
                continue
            name = str(node.get("class_type") or "").strip()
            if not name:
                errors.append(f"missing class_type: {node_id}")
                continue
            checked_nodes.append(name)
            if name not in info:
                errors.append(f"missing node: {name}")
                continue
            node_inputs = info[name].get("input", {})
            available_inputs = {
                **(node_inputs.get("required", {}) or {}),
                **(node_inputs.get("optional", {}) or {}),
            }
            for key in self._MODEL_ASSET_INPUTS:
                value = node["inputs"].get(key)
                spec = available_inputs.get(key)
                if value and spec and isinstance(spec[0], list) and value not in spec[0]:
                    errors.append(f"missing model: {key}={value}")
                if value:
                    checked_assets.append({
                        "node_id": str(node_id),
                        "class_type": name,
                        "input": key,
                        "value": str(value),
                        "verified": bool(spec and isinstance(spec[0], list) and value in spec[0]),
                    })
        if errors:
            raise ComfyUIError("ComfyUI preflight failed: " + "; ".join(errors))
        return {
            "node_count": len(checked_nodes),
            "node_classes": sorted(set(checked_nodes)),
            "model_assets": checked_assets,
        }

    def free_memory(self) -> None:
        response = self.client.post(f"{self.base_url}/free", json={"unload_models": True, "free_memory": True})
        response.raise_for_status()

    def release_generation_resources(self) -> None:
        self.free_memory()

    def _submit_and_wait(
        self,
        workflow: Dict,
        output_path: Optional[str] = None
    ) -> str:
        """
        提交工作流并等待完成
        
        Args:
            workflow: 工作流字典
            output_path: 输出文件路径（可选）
            
        Returns:
            生成的图像文件路径
            
        Raises:
            ComfyUIError: 如果提交或执行失败
        """
        try:
            config = self.workflow_manager.get_current_workflow()
            configured_output = config.parameters.default.get("output_node") if config else None
            mapping = {name: str(index + 1) for index, name in enumerate(config.nodes)} if config else {}
            output_node = ImageWorkflowGraph(workflow).output_node(mapping.get(configured_output))
            return self._run_submitted_job(
                workflow, output_path, "image", output_node,
                lambda result: self._get_generated_image(result, output_path, output_node),
            )
            
        except ComfyUIError:
            raise
        except Exception as e:
            raise ComfyUIError(f"工作流执行失败: {e}") from e

    def generate_video(
        self,
        prompt: str,
        reference_image: str,
        output_path: str,
        end_image: Optional[str] = None,
        keyframe_images: Optional[List[Dict]] = None,
        continuity_reference_image: Optional[str] = None,
        reference_images: Optional[List[str]] = None,
        reference_videos: Optional[List[str]] = None,
        reference_audios: Optional[List[str]] = None,
        negative_prompt: str = "",
        width: int = 1024,
        height: int = 576,
        duration_seconds: float = 5.0,
        fps: int = 8,
        seed: int = -1,
        workflow_path: Optional[str] = None,
        bindings_path: Optional[str] = None,
        motion_bucket_id: int = 127,
        noise_aug_strength: float = 0.02,
        quality_mode: Optional[str] = None,
        repair_action: Optional[str] = None,
        quality_pipeline: Optional[dict] = None,
        shot_plan: Optional[dict] = None,
        local_engine_route: Optional[dict] = None,
    ) -> str:
        """Run a user-supplied ComfyUI image-to-video API workflow."""
        path = self._resolve_video_workflow_path(workflow_path)
        if not path:
            raise ComfyUIError("未配置 COMFYUI_VIDEO_WORKFLOW_PATH，无法使用 ComfyUI 视频工作流")
        if not reference_image:
            raise ComfyUIError("ComfyUI 视频生成需要 reference_image")
        if (
            isinstance(duration_seconds, bool) or isinstance(fps, bool)
            or not isinstance(duration_seconds, (int, float))
            or not isinstance(fps, (int, float))
            or not math.isfinite(duration_seconds) or duration_seconds <= 0
            or not math.isfinite(fps) or fps <= 0
            or not math.isfinite(duration_seconds * fps)
        ):
            raise ComfyUIError("Video duration and fps must be finite positive numbers")
        num_frames = math.ceil(duration_seconds * fps)
        # LTXV's latent length is constrained to 8n+1 frames. Passing an
        # arbitrary count such as 16 makes ComfyUI silently clamp to 9 frames,
        # producing a clip much shorter than the dialogue contract. Round to
        # the nearest valid length before binding the workflow.
        workflow_hint = str(path or "").lower()
        if "ltx" in workflow_hint:
            num_frames = max(9, 8 * round((num_frames - 1) / 8) + 1)
        elif "wan" in workflow_hint:
            num_frames = max(5, 4 * math.ceil((num_frames - 1) / 4) + 1)
        if seed == -1:
            seed = secrets.randbelow(2**32 - 1) + 1
        normalized_keyframes = self._normalize_video_keyframes(keyframe_images, num_frames)
        workflow_file = Path(path)
        if not workflow_file.is_absolute():
            workflow_file = Path.cwd() / workflow_file
        if not workflow_file.is_file():
            raise ComfyUIError(f"ComfyUI 视频工作流不存在: {workflow_file}")
        workflow = json.loads(workflow_file.read_text(encoding="utf-8"))
        try:
            binding_manifest = load_video_workflow_bindings(
                workflow_file,
                bindings_path if bindings_path is not None else getattr(settings, "COMFYUI_VIDEO_BINDINGS_PATH", ""),
            )
        except VideoWorkflowBindingError as exc:
            raise ComfyUIError(str(exc)) from exc
        if binding_manifest.get("status") == "configured":
            binding_validation = validate_video_workflow_bindings(workflow, binding_manifest)
            if binding_validation["status"] != "valid":
                raise ComfyUIError(
                    "ComfyUI 视频绑定清单无效: " + "; ".join(binding_validation["errors"])
                )

        def has_control(names: set[str]) -> bool:
            return self._workflow_contains_any_placeholder(workflow, names) or binding_has_control(
                binding_manifest, names,
            )

        plan = shot_plan if isinstance(shot_plan, dict) else {}
        spatial_plan = plan.get("spatial_plan") if isinstance(plan.get("spatial_plan"), dict) else {}
        has_native_end_control = has_control({"end_image", "last_frame"})
        has_temporal_keyframe_control = bool(
            has_control({"keyframe_images_json"})
            or (
                has_control({"keyframe_images"})
                and has_control({"keyframe_indices"})
            )
        )
        if end_image and not (has_native_end_control or has_temporal_keyframe_control):
            raise ComfyUIError(
                "ComfyUI 视频工作流未接入 end_image/last_frame 或时间关键帧控制，无法安全使用末帧控制"
            )
        if normalized_keyframes and not has_temporal_keyframe_control:
            raise ComfyUIError(
                "ComfyUI 视频工作流未接入 keyframe_images_json，或未同时接入 "
                "keyframe_images/keyframe_indices，无法安全使用中间关键帧"
            )
        if end_image and has_temporal_keyframe_control and not has_native_end_control:
            if any(item["frame_index"] == num_frames - 1 for item in normalized_keyframes):
                raise ComfyUIError("时间关键帧已占用最终帧，无法再合并独立末帧")
            normalized_keyframes.append({
                "path": str(end_image),
                "frame_index": num_frames - 1,
                "strength": 1.0,
                "role": "closing_frame",
            })
        if continuity_reference_image and not has_control({
            "continuity_reference_image", "continuity_image", "previous_last_frame",
        }):
            raise ComfyUIError(
                "ComfyUI 视频工作流未接入连续帧占位符，无法安全使用上一镜头尾帧"
            )
        directive = ""
        if spatial_plan and (not has_control({"spatial_plan_json"}) or not has_control({"spatial_control_references_json"})):
            from src.services.generation_provider import _spatial_prompt_directive
            directive = _spatial_prompt_directive(plan)
        if spatial_plan and not has_control({"spatial_plan_json"}):
            if not directive or directive not in prompt or not has_control({"prompt", "positive_prompt"}):
                raise ComfyUIError(
                    "ComfyUI 视频工作流未接入 {spatial_plan_json} 或完整的空间提示词，无法安全使用镜头空间契约"
                )
        if spatial_plan.get("control_references") and not has_control({"spatial_control_references_json"}):
            controls = spatial_plan["control_references"]
            prompt_only = isinstance(controls, dict) and all(
                key.endswith("_prompt") and isinstance(value, str)
                for key, value in controls.items()
            )
            if not prompt_only or not directive or directive not in prompt:
                raise ComfyUIError(
                    "ComfyUI 视频工作流未接入 {spatial_control_references_json}，无法安全使用动作控制参考"
                )
        spatial_asset_pack = plan.get("spatial_asset_pack") if isinstance(plan.get("spatial_asset_pack"), dict) else {}
        if spatial_asset_pack and not has_control({"spatial_asset_pack_json", "spatial_scene_contract_hash"}):
            raise ComfyUIError(
                "ComfyUI 视频工作流未接入空间资产契约占位符，无法安全生成"
            )
        if reference_videos and not has_control({"reference_videos_json", "driving_video"}):
            raise ComfyUIError(
                "ComfyUI 视频工作流未接入 {reference_videos_json} 或 {driving_video}，无法安全使用参考视频"
            )
        missing_videos = [str(path) for path in reference_videos or [] if path and not Path(path).is_file()]
        if missing_videos:
            raise ComfyUIError("参考视频不存在: " + ", ".join(missing_videos))
        if reference_audios and not has_control({"reference_audios_json"}):
            if not has_control({"performance_audio"}):
                raise ComfyUIError(
                    "ComfyUI 视频工作流未接入 {reference_audios_json} 或 {performance_audio}，无法安全使用参考音频"
                )
        missing_audios = [str(path) for path in reference_audios or [] if path and not Path(path).is_file()]
        if missing_audios:
            raise ComfyUIError("参考音频不存在: " + ", ".join(missing_audios))
        route = local_engine_route if isinstance(local_engine_route, dict) else {}
        route_profile = str(route.get("model_profile") or "").strip().lower()
        route_requirements = set(route.get("requested_capabilities") or [])
        union_mode = ltx_union.mode(plan)
        if union_mode or route_profile in ltx_union.PROFILES.values() or ltx_union.has_graph(workflow):
            if not union_mode or route_profile != ltx_union.PROFILES.get(union_mode):
                raise ComfyUIError("Union Control 控制模式与已注册的引擎不匹配")
            record = plan.get("union_reference") or {}
            if (normalized_keyframes or end_image or reference_audios or continuity_reference_image
                    or reference_videos != [record.get("path")] or record.get("mode") != union_mode
                    or not union_reference.current(record)
                    or not plan.get("motion_reference_video")
                    or Path(plan["motion_reference_video"]).resolve() != Path(record["source"])):
                raise ComfyUIError("Union Control 只接受本镜头的首帧和已校验的参考视频")
            try:
                motion_tracks.require_track_canvas(width, height)
                num_frames = motion_tracks.track_frame_count(duration_seconds, fps, settings.GENERATION_VIDEO_MAX_FRAMES)
                union_reference.verify_clip(record["path"], width, height, num_frames, fps)
                active = ltx_union.inspect_graph(workflow, settings.COMFYUI_VIDEO_OUTPUT_NODE.strip(),
                                                 expected_mode=union_mode)
                binding = (binding_manifest.get("bindings") or {}).get("driving_video")
                if isinstance(binding, dict):
                    binding = [binding]
                if (workflow[active["loader"]]["inputs"].get("file") != "{driving_video}"
                        and not any(str(t.get("node_id")) == active["loader"] and t.get("input") == "file"
                                    for t in binding or [])):
                    raise ValueError("Bind driving_video to the connected LoadVideo.file")
            except ValueError as exc:
                raise ComfyUIError(str(exc)) from exc
        tracks = motion_tracks.plan_tracks(plan)
        payload = ""
        if tracks or route_profile == motion_tracks.PROFILE or motion_tracks.has_track_graph(workflow):
            if not tracks or route_profile != motion_tracks.PROFILE or not motion_tracks.direct_track_binding(
                workflow, binding_manifest,
            ):
                raise ComfyUIError("LTX 轨迹镜头需要专用引擎及直接绑定到 LTXVDrawTracks.tracks 的 motion_tracks_json")
            if normalized_keyframes or end_image or reference_videos or reference_audios:
                raise ComfyUIError("LTX 轨迹镜头只支持首帧和运动轨迹")
            try:
                motion_tracks.require_track_canvas(width, height)
                motion_tracks.tracked_output(workflow, settings.COMFYUI_VIDEO_OUTPUT_NODE.strip())
                num_frames = motion_tracks.track_frame_count(duration_seconds, fps, settings.GENERATION_VIDEO_MAX_FRAMES)
                payload = motion_tracks.track_payload(tracks, num_frames, width, height)
            except ValueError as exc:
                raise ComfyUIError(str(exc)) from exc
        if (
            route_profile == "hunyuanvideo_avatar"
            and "performance_control" in route_requirements
            and not has_control({"performance_audio"})
        ):
            raise ComfyUIError(
                "HunyuanVideo-Avatar 工作流必须把 performance_audio 绑定到真实音频条件节点"
            )
        if (
            route_profile in {"wan_2_2_animate", "hunyuan_custom"}
            and (
                "motion_control" in route_requirements
                or (route_profile == "wan_2_2_animate" and "performance_control" in route_requirements)
            )
            and not has_control({"driving_video"})
        ):
            raise ComfyUIError(
                f"{route_profile} 动作工作流必须把 driving_video 绑定到真实视频条件节点"
            )
        if (
            reference_images
            and len({str(Path(path).resolve()) for path in reference_images if path}) > 1
            and not has_control({"reference_images_json"})
        ):
            profile = inspect_local_video_workflow(workflow)
            if str(profile.get("model_family") or "").startswith("wan"):
                # Wan 1.x's start/end image conditioning is not an arbitrary
                # character-sheet stack. The accepted opening frame already
                # contains the frozen identity, so discard extra references
                # instead of claiming they were consumed by the graph.
                logger.warning(
                    "Wan 工作流未接入多参考图控制，将仅使用已审核的首帧: %s",
                    ", ".join(str(path) for path in reference_images[1:]),
                )
                reference_images = [reference_image]
            else:
                raise ComfyUIError(
                    "ComfyUI 视频工作流未接入 {reference_images_json}，无法安全使用多张参考图"
                )
        uploaded_reference = self._upload_reference_image(reference_image)
        uploaded_references = [uploaded_reference]
        seen_reference_paths = {str(Path(reference_image).resolve())}
        for reference_path in reference_images or []:
            if not reference_path:
                continue
            resolved_reference_path = str(Path(reference_path).resolve())
            if resolved_reference_path in seen_reference_paths:
                continue
            uploaded_references.append(self._upload_reference_image(reference_path))
            seen_reference_paths.add(resolved_reference_path)
        uploaded_reference_videos = [
            self._upload_input_media(path) for path in reference_videos or [] if path
        ]
        uploaded_reference_audios = [
            self._upload_input_media(path) for path in reference_audios or [] if path
        ]
        uploaded_end = (
            self._upload_reference_image(end_image)
            if end_image and has_native_end_control
            else uploaded_reference
        )
        uploaded_keyframes = [
            {
                **item,
                "source_path": item["path"],
                "path": self._upload_reference_image(item["path"]),
            }
            for item in normalized_keyframes
        ]
        continuity_fallback = not continuity_reference_image
        # The first shot has no previous tail frame. Reuse its verified opening
        # frame so a required continuity LoadImage node never receives an
        # invalid empty filename; later shots always use the explicit tail.
        uploaded_continuity = (
            self._upload_reference_image(continuity_reference_image)
            if continuity_reference_image else uploaded_reference
        )
        pipeline = quality_pipeline if isinstance(quality_pipeline, dict) else {}
        spatial_asset_pack = plan.get("spatial_asset_pack") if isinstance(plan.get("spatial_asset_pack"), dict) else {}
        replacements = {
            "prompt": prompt,
            "positive_prompt": prompt,
            "negative_prompt": negative_prompt or "",
            "reference_image": uploaded_reference,
            motion_tracks.CONTROL: payload,
            "reference_images_json": json.dumps(uploaded_references, ensure_ascii=False),
            "reference_image_count": len(uploaded_references),
            "reference_videos_json": json.dumps(uploaded_reference_videos, ensure_ascii=False),
            "reference_audios_json": json.dumps(uploaded_reference_audios, ensure_ascii=False),
            "driving_video": uploaded_reference_videos[0] if uploaded_reference_videos else "",
            "performance_audio": uploaded_reference_audios[0] if uploaded_reference_audios else "",
            "reference_video_count": len([path for path in reference_videos or [] if path]),
            "reference_audio_count": len([path for path in reference_audios or [] if path]),
            "start_image": uploaded_reference,
            "first_frame": uploaded_reference,
            "end_image": uploaded_end,
            "last_frame": uploaded_end,
            "keyframe_images": [item["path"] for item in uploaded_keyframes],
            "keyframe_indices": [item["frame_index"] for item in uploaded_keyframes],
            "keyframe_strengths": [item["strength"] for item in uploaded_keyframes],
            "keyframe_roles": [item["role"] for item in uploaded_keyframes],
            "keyframe_images_json": json.dumps(uploaded_keyframes, ensure_ascii=False),
            "keyframe_count": len(uploaded_keyframes),
            # Keep the previous shot's verified tail frame separate from the
            # current shot's opening/end-frame controls. Custom workflows can
            # bind this to a temporal-conditioning node without changing the
            # legacy first-frame behavior.
            "continuity_reference_image": uploaded_continuity,
            "continuity_image": uploaded_continuity,
            "previous_last_frame": uploaded_continuity,
            "continuity_reference_fallback": "current_reference" if continuity_fallback else "",
            "image": uploaded_reference,
            "width": width,
            "height": height,
            # Keep compatibility with older API workflows that used the
            # video_* names before the shared video contract was introduced.
            "video_width": width,
            "video_height": height,
            "duration_seconds": duration_seconds,
            "num_frames": num_frames,
            "video_frames": num_frames,
            "frame_count": num_frames,
            "fps": fps,
            "video_fps": fps,
            "seed": seed,
            "steps": int(getattr(settings, "GENERATION_VIDEO_STEPS", getattr(settings, "GENERATION_STEPS", 28))),
            "cfg": float(getattr(settings, "GENERATION_VIDEO_CFG", getattr(settings, "GENERATION_CFG", 6.0))),
            "output_prefix": Path(output_path).stem,
            "motion_bucket_id": motion_bucket_id,
            "noise_aug_strength": noise_aug_strength,
            "quality_mode": quality_mode or "",
            "quality_profile": quality_mode or "",
            "repair_action": repair_action or "",
            "quality_pipeline": pipeline,
            "quality_pipeline_json": json.dumps(pipeline, ensure_ascii=False),
            "quality_pipeline_stages": ", ".join(str(item) for item in pipeline.get("stages", []) or []),
            "quality_pipeline_prompt": str(pipeline.get("prompt_directive") or ""),
            "quality_pipeline_negative": str(pipeline.get("negative_directive") or ""),
            # These JSON placeholders let a ComfyUI workflow consume the same
            # spatial contract as the remote provider. Workflows that do not
            # use the placeholders remain backwards-compatible.
            "shot_plan_json": json.dumps(plan, ensure_ascii=False, sort_keys=True),
            "spatial_plan_json": json.dumps(spatial_plan, ensure_ascii=False, sort_keys=True),
            "spatial_control_references_json": json.dumps(
                spatial_plan.get("control_references") or {}, ensure_ascii=False, sort_keys=True,
            ),
            "spatial_asset_pack_json": json.dumps(spatial_asset_pack, ensure_ascii=False, sort_keys=True),
            "spatial_scene_contract_hash": str(spatial_asset_pack.get("scene_contract_hash") or ""),
        }
        workflow = self._replace_workflow_placeholders(workflow, replacements)
        # A first/last-frame Wan graph cannot be used without an approved end
        # frame. Fall back to its native image-to-video variant when the graph
        # is a legacy export and the previous tail is the only continuity cue.
        if not end_image:
            for node in workflow.values():
                # Never feed the opening back as a synthetic ending on a single-frame shot.
                if isinstance(node, dict) and node.get("class_type") == "ShortDramaWanEndLatent":
                    node["inputs"].pop("ending", None)
                    continue
                if not isinstance(node, dict) or node.get("class_type") != "WanFirstLastFrameToVideo":
                    continue
                node["class_type"] = "WanImageToVideo"
                inputs = node.get("inputs") or {}
                start_vision = inputs.get("clip_vision_start_image")
                inputs.pop("end_image", None)
                inputs.pop("clip_vision_end_image", None)
                inputs.pop("clip_vision_start_image", None)
                if (continuity_reference_image and isinstance(start_vision, list)
                        and len(start_vision) == 2):
                    inputs["clip_vision_output"] = start_vision
        if binding_manifest.get("status") == "configured":
            try:
                workflow = apply_video_workflow_bindings(workflow, binding_manifest, replacements)
            except VideoWorkflowBindingError as exc:
                raise ComfyUIError(f"ComfyUI 视频绑定应用失败: {exc}") from exc
        output_node = settings.COMFYUI_VIDEO_OUTPUT_NODE.strip() or None
        if tracks:
            try:
                output_node = motion_tracks.verify_resolved_tracks(
                    workflow, payload, width, height, num_frames, fps, output_node or "", opening=uploaded_reference, controls=replacements,
                )
            except ValueError as exc:
                raise ComfyUIError(str(exc)) from exc
        if union_mode:
            try:
                output_node = ltx_union.verify(
                    workflow, output_node or "", width, height, num_frames, fps, opening=uploaded_reference,
                    driving=uploaded_reference_videos[0], expected_mode=union_mode, controls=replacements,
                )["output"]
            except ValueError as exc:
                raise ComfyUIError(str(exc)) from exc
        if output_node and output_node not in workflow:
            raise ComfyUIError(f"Configured video output node does not exist: {output_node}")
        if output_node is None:
            save_nodes = [key for key, node in workflow.items()
                          if node.get("class_type") in {"VHS_VideoCombine", "SaveVideo"}]
            if len(save_nodes) == 1:
                output_node = save_nodes[0]
            elif len(save_nodes) > 1:
                raise ComfyUIError("Video graph has several save nodes; configure COMFYUI_VIDEO_OUTPUT_NODE")
        self.preflight(workflow)
        artifact = Path(output_path).with_suffix(".workflow.json")
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text(json.dumps(workflow, ensure_ascii=False, indent=2), encoding="utf-8")
        return self._run_submitted_job(
            workflow, output_path, "video", output_node,
            lambda result: self._get_generated_media(
                result, output_path, media_keys=("videos", "gifs", "images"), output_node_id=output_node,
            ),
        )

    @staticmethod
    def _normalize_video_keyframes(
        keyframes: Optional[List[Dict]],
        num_frames: int,
    ) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        occupied: set[int] = set()
        for index, raw in enumerate(keyframes or []):
            if not isinstance(raw, dict):
                raise ComfyUIError("Each video keyframe must be an object")
            path = str(raw.get("path") or "").strip()
            if not path or not Path(path).is_file():
                raise ComfyUIError(f"Video keyframe image does not exist: {path or index}")
            frame_index = raw.get("frame_index")
            if isinstance(frame_index, bool) or not isinstance(frame_index, int):
                raise ComfyUIError("Video keyframe frame_index must be an integer")
            if frame_index < 0 or frame_index >= num_frames:
                raise ComfyUIError(
                    f"Video keyframe frame_index {frame_index} is outside [0, {num_frames - 1}]"
                )
            if frame_index in occupied:
                raise ComfyUIError(f"Duplicate video keyframe frame_index: {frame_index}")
            strength = raw.get("strength", 1.0)
            if (
                isinstance(strength, bool)
                or not isinstance(strength, (int, float))
                or not math.isfinite(float(strength))
                or not 0.0 < float(strength) <= 1.0
            ):
                raise ComfyUIError("Video keyframe strength must be within (0, 1]")
            occupied.add(frame_index)
            normalized.append({
                "path": path,
                "frame_index": frame_index,
                "strength": float(strength),
                "role": str(raw.get("role") or "keyframe").strip() or "keyframe",
            })
        return sorted(normalized, key=lambda item: item["frame_index"])

    def _prompt_is_live(self, prompt_id: str) -> bool | None:
        """Check whether a persisted ComfyUI prompt can be safely resumed.

        ``None`` means the server could not be queried. That is different from
        ``False``: an unavailable server must not cause a second submission for
        a job whose first submission outcome is still unknown.
        """
        try:
            response = self.client.get(f"{self.base_url}/history/{prompt_id}", timeout=15)
            response.raise_for_status()
            history = response.json()
            if isinstance(history, dict) and prompt_id in history:
                return True
            queue = self.client.get(f"{self.base_url}/queue", timeout=15)
            queue.raise_for_status()
            payload = queue.json()
            if isinstance(payload, dict):
                for key in ("queue_pending", "queue_running"):
                    for item in payload.get(key) or []:
                        if isinstance(item, (list, tuple)) and prompt_id in item:
                            return True
            # History can be cleared or lost after a restart; an empty queue
            # alone cannot establish that resubmission is safe.
            return None
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return None

    def _run_submitted_job(self, workflow, output_path, kind, output_node, download):
        from src.services.generation_review import fingerprint, write_report

        workflow_sha256 = fingerprint(workflow)
        existing_job = None
        if output_path:
            job_path = Path(output_path).with_suffix(".job.json")
            try:
                candidate = json.loads(job_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                candidate = None
            if (
                isinstance(candidate, dict)
                and candidate.get("workflow_sha256") == workflow_sha256
                and candidate.get("kind") == kind
                and candidate.get("server") == self.base_url
                and candidate.get("status") in {"observing", "observation_required", "downloading"}
                and isinstance(candidate.get("prompt_id"), str)
                and candidate.get("prompt_id")
            ):
                existing_job = candidate

        job = {
            "status": "submitting", "kind": kind, "server": self.base_url,
            "output_path": str(output_path) if output_path else None,
            "output_node": output_node, "workflow_sha256": workflow_sha256,
        }
        if existing_job:
            live = self._prompt_is_live(str(existing_job["prompt_id"]))
            if live is None:
                raise ComfyUIWaitTimeout(
                    "ComfyUI is unavailable while checking a persisted prompt; "
                    "the job was not resubmitted",
                    prompt_id=str(existing_job["prompt_id"]),
                )
            if not live:
                raise ComfyUIWaitTimeout(
                    "Cannot establish the persisted prompt's outcome; the job was not resubmitted",
                    prompt_id=str(existing_job["prompt_id"]),
                )

        if existing_job:
            job.update(existing_job)
            job.update(status="resuming", output_node=output_node)

        def record():
            if output_path:
                try:
                    write_report(Path(output_path).with_suffix(".job.json"), job)
                except OSError as exc:
                    logger.warning("Cannot persist ComfyUI job state: {}", exc)

        record()
        try:
            prompt_id = str(existing_job["prompt_id"]) if existing_job else self._submit_workflow(workflow)
            job.update(status="observing", prompt_id=prompt_id)
            record()
            result = self._wait_for_completion(prompt_id)
            job["status"] = "downloading"
            record()
            for attempt in range(self.max_retries):
                try:
                    path = download(result)
                    job["status"] = "completed"
                    record()
                    return path
                except (ComfyUIError, OSError):
                    if attempt + 1 == self.max_retries:
                        raise
                    time.sleep(2 ** attempt)
        except (ComfyUIWaitTimeout, ComfyUIRecoverableWaitTimeout) as exc:
            job.update(status="observation_required", error=str(exc))
            if exc.prompt_id:
                job["prompt_id"] = exc.prompt_id
            if getattr(exc, "client_id", None):
                job["client_id"] = exc.client_id
            record()
            raise
        except Exception as exc:
            job.update(status="failed", error=str(exc))
            record()
            raise

    def _replace_workflow_placeholders(self, value: Any, replacements: Dict[str, Any]) -> Any:
        if isinstance(value, dict):
            return {
                key: self._replace_workflow_placeholders(item, replacements)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [self._replace_workflow_placeholders(item, replacements) for item in value]
        if isinstance(value, str):
            # Exact placeholders retain numeric/container types. Substitution
            # is one-pass so literal braces in prompts are never expanded again.
            match = re.fullmatch(r"\{([A-Za-z_][A-Za-z_0-9]*)\}", value)
            if match and match.group(1) in replacements:
                return copy.deepcopy(replacements[match.group(1)])
            return re.sub(
                r"\{([A-Za-z_][A-Za-z_0-9]*)\}",
                lambda item: str(replacements[item.group(1)])
                if item.group(1) in replacements else item.group(0),
                value,
            )
        return copy.deepcopy(value)

    @staticmethod
    def _workflow_contains_placeholder(value: Any, name: str) -> bool:
        marker = "{" + name + "}"
        if isinstance(value, dict):
            return any(ComfyUIService._workflow_contains_placeholder(item, name) for item in value.values())
        if isinstance(value, list):
            return any(ComfyUIService._workflow_contains_placeholder(item, name) for item in value)
        return isinstance(value, str) and marker in value

    @staticmethod
    def _workflow_contains_any_placeholder(value: Any, names: set[str]) -> bool:
        return any(ComfyUIService._workflow_contains_placeholder(value, name) for name in names)
    
    def _submit_workflow(self, workflow: Dict) -> str:
        """
        提交工作流到 ComfyUI
        
        Args:
            workflow: 工作流字典
            
        Returns:
            Prompt ID
            
        Raises:
            ComfyUIError: 如果提交失败
        """
        data = {"prompt": workflow, "client_id": str(uuid.uuid4())}
        for attempt in range(self.max_retries):
            try:
                response = self.client.post(f"{self.base_url}/prompt", json=data)
                break
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                if attempt + 1 == self.max_retries:
                    raise ComfyUIError(f"Cannot connect to ComfyUI: {exc}") from exc
                time.sleep(2 ** attempt)
            except httpx.RequestError as exc:
                raise ComfyUIWaitTimeout(
                    f"Submission outcome is unknown; inspect ComfyUI queue/history for client_id={data['client_id']} before retrying",
                    client_id=data["client_id"],
                ) from exc
        try:
            if response.status_code >= 500:
                raise ComfyUIWaitTimeout(
                    f"Submission returned HTTP {response.status_code}; inspect queue/history before retrying client_id={data['client_id']}",
                    client_id=data["client_id"],
                )
            if response.status_code != 200:
                raise ComfyUIError(f"提交工作流失败: HTTP {response.status_code}: {response.text[:2000]}")
            
            result = response.json()
            prompt_id = result.get("prompt_id") if isinstance(result, dict) else None
            
            if not isinstance(prompt_id, str) or not prompt_id:
                raise ComfyUIWaitTimeout(
                    f"Missing prompt_id after submission; inspect queue/history before retrying client_id={data['client_id']}",
                    client_id=data["client_id"],
                )
            
            logger.debug(f"工作流已提交: prompt_id={prompt_id}")
            
            return prompt_id
            
        except ComfyUIError:
            raise
        except ValueError as exc:
            raise ComfyUIWaitTimeout(
                f"Invalid submission response; inspect queue/history before retrying client_id={data['client_id']}",
                client_id=data["client_id"],
            ) from exc
        except Exception as e:
            raise ComfyUIError(f"提交工作流异常: {e}") from e
    
    def _wait_for_completion(self, prompt_id: str, poll_interval: int = 2) -> Dict:
        """
        等待工作流完成
        
        Args:
            prompt_id: Prompt ID
            poll_interval: 轮询间隔（秒，默认 2）
            
        Returns:
            执行结果
            
        Raises:
            ComfyUIError: 如果执行失败或超时
        """
        start_time = time.monotonic()
        unavailable_since: float | None = None
        unavailable_failures = 0
        
        while True:
            # 检查超时
            if time.monotonic() - start_time > self.timeout:
                raise ComfyUIRecoverableWaitTimeout(
                    f"ComfyUI job {prompt_id} observation timed out; inspect /history/{prompt_id} before retrying",
                    prompt_id=prompt_id,
                )
            
            try:
                # 查询历史记录
                remaining = self.timeout - (time.monotonic() - start_time)
                response = self.client.get(
                    f"{self.base_url}/history/{prompt_id}",
                    timeout=min(15.0, max(0.1, remaining)),
                )
                
                if response.status_code != 200:
                    logger.warning(f"查询历史记录失败: HTTP {response.status_code}")
                    time.sleep(poll_interval)
                    continue
                
                history = response.json()
                # A successful response means the service is alive again. The
                # grace window only applies to a continuous outage after the
                # prompt was accepted.
                unavailable_since = None
                unavailable_failures = 0
                
                # 检查是否完成
                if prompt_id in history:
                    result = history[prompt_id]
                    
                    # 检查状态
                    status = result.get("status", {})
                    
                    if status.get("status_str") == "error":
                        for entry in status.get("messages") or []:
                            if (not isinstance(entry, (list, tuple)) or len(entry) != 2
                                    or entry[0] != "execution_error" or not isinstance(entry[1], dict)):
                                continue
                            detail = str(entry[1].get("exception_message", "")).lower()
                            if "winerror 1455" in detail or "os error 1455" in detail or "页面文件太小" in detail:
                                raise ComfyUIError(
                                    "Windows 可提交内存不足（1455）。请释放闲置模型后重试，"
                                    "并检查视频工作流是否使用预转换的 FP8 权重。"
                                )
                        raise ComfyUIError(f"工作流执行失败: {status.get('messages', [])}")
                    if status.get("completed"):
                        logger.debug(f"工作流执行完成: prompt_id={prompt_id}")
                        return result
                    
                
                # 继续等待
                time.sleep(poll_interval)
                
            except ComfyUIError:
                raise
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                now = time.monotonic()
                unavailable_since = unavailable_since or now
                unavailable_failures += 1
                grace = max(1.0, float(getattr(settings, "COMFYUI_UNAVAILABLE_GRACE_SECONDS", 30)))
                max_failures = max(1, int(getattr(settings, "COMFYUI_UNAVAILABLE_MAX_FAILURES", 5)))
                logger.warning(
                    "ComfyUI unavailable while observing prompt {} ({}/{}): {}",
                    prompt_id, unavailable_failures, max_failures, exc,
                )
                if (
                    unavailable_failures >= max_failures
                    and now - unavailable_since >= grace
                ):
                    raise ComfyUIWaitTimeout(
                        f"ComfyUI became unavailable while observing job {prompt_id}; "
                        "the worker may have crashed or run out of VRAM. Inspect ComfyUI logs "
                        "before retrying; the prompt was not resubmitted.",
                        prompt_id=prompt_id,
                    ) from exc
                time.sleep(min(poll_interval, max(0.05, grace - (now - unavailable_since))))
            except Exception as e:
                logger.warning(f"查询工作流状态异常: {e}")
                time.sleep(poll_interval)
    
    def _get_generated_image(
        self,
        result: Dict,
        output_path: Optional[str] = None,
        output_node_id: Optional[str] = None,
    ) -> str:
        """
        获取生成的图像
        
        Args:
            result: 执行结果
            output_path: 输出文件路径（可选）
            
        Returns:
            图像文件路径
            
        Raises:
            ComfyUIError: 如果获取失败
        """
        try:
            # 从结果中提取图像信息
            outputs = result.get("outputs", {})
            
            # 查找 SaveImage 节点的输出
            for node_id, node_output in outputs.items():
                if output_node_id is not None and str(node_id) != output_node_id:
                    continue
                if "images" in node_output:
                    images = node_output["images"]
                    
                    if images and len(images) > 0:
                        image_info = images[0]
                        filename = image_info.get("filename")
                        subfolder = image_info.get("subfolder", "")
                        
                        if not filename:
                            raise ComfyUIError("未找到生成的图像文件名")
                        
                        # 下载图像
                        image_path = self._download_image(
                            filename=filename,
                            subfolder=subfolder,
                            output_path=output_path
                        )
                        
                        return image_path
            
            raise ComfyUIError("未找到生成的图像")
            
        except ComfyUIError:
            raise
        except Exception as e:
            raise ComfyUIError(f"获取生成的图像失败: {e}") from e

    def _get_generated_media(
        self,
        result: Dict,
        output_path: Optional[str] = None,
        media_keys: tuple[str, ...] = ("videos", "gifs", "images"),
        output_node_id: Optional[str] = None,
    ) -> str:
        try:
            outputs = result.get("outputs", {})
            candidates = []
            for key_index, key in enumerate(media_keys):
                for _node_id, node_output in outputs.items():
                    if output_node_id is not None and str(_node_id) != output_node_id:
                        continue
                    for media_info in node_output.get(key, []) or []:
                        filename = media_info.get("filename")
                        subfolder = media_info.get("subfolder", "")
                        media_type = media_info.get("type", "output")
                        if not filename:
                            raise ComfyUIError("未找到生成的媒体文件名")
                        if Path(filename).suffix.lower() not in {".mp4", ".webm", ".mov", ".mkv", ".avi", ".gif"}:
                            continue
                        candidates.append((Path(filename).suffix.lower() == ".gif", key_index, filename, subfolder, media_type))
            if candidates:
                _animated, _key_index, filename, subfolder, media_type = min(candidates, key=lambda item: item[:2])
                return self._download_media(
                    filename=filename, subfolder=subfolder, media_type=media_type, output_path=output_path,
                )
            raise ComfyUIError("未找到生成的视频或媒体输出")
        except ComfyUIError:
            raise
        except Exception as e:
            raise ComfyUIError(f"获取生成的视频失败: {e}") from e
    
    def _download_image(
        self,
        filename: str,
        subfolder: str = "",
        output_path: Optional[str] = None
    ) -> str:
        """
        下载生成的图像
        
        Args:
            filename: 文件名
            subfolder: 子文件夹
            output_path: 输出文件路径（可选）
            
        Returns:
            本地文件路径
            
        Raises:
            ComfyUIError: 如果下载失败
        """
        try:
            # 构建下载 URL
            params = {
                "filename": filename,
                "subfolder": subfolder,
                "type": "output"
            }
            
            # 下载图像
            response = self.client.get(
                f"{self.base_url}/view",
                params=params
            )
            
            if response.status_code != 200:
                raise ComfyUIError(f"下载图像失败: HTTP {response.status_code}")
            
            # 确定输出路径
            if not output_path:
                # 使用临时目录
                output_dir = Path("./storage/temp")
                output_dir.mkdir(parents=True, exist_ok=True)
                output_path = str(output_dir / Path(filename).name)
            
            # 保存图像
            self._save_download(response.content, Path(output_path), verify_image=True)
            
            logger.debug(f"图像已保存: {output_path}")
            
            return output_path
            
        except Exception as e:
            raise ComfyUIError(f"下载图像失败: {e}") from e

    def _download_media(
        self,
        filename: str,
        subfolder: str = "",
        media_type: str = "output",
        output_path: Optional[str] = None,
    ) -> str:
        try:
            response = self.client.get(
                f"{self.base_url}/view",
                params={"filename": filename, "subfolder": subfolder, "type": media_type or "output"},
            )
            if response.status_code != 200:
                raise ComfyUIError(f"下载媒体失败: HTTP {response.status_code}")
            if not output_path:
                output_dir = Path("./storage/temp")
                output_dir.mkdir(parents=True, exist_ok=True)
                output_path = str(output_dir / Path(filename).name)
            self._save_download(response.content, Path(output_path))
            logger.debug(f"媒体已保存: {output_path}")
            return output_path
        except Exception as e:
            raise ComfyUIError(f"下载媒体失败: {e}") from e

    @staticmethod
    def _save_download(content: bytes, target: Path, *, verify_image: bool = False) -> None:
        if not content:
            raise ComfyUIError("Downloaded media is empty")
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f"{target.name}.{uuid.uuid4().hex}.download")
        try:
            temporary.write_bytes(content)
            if verify_image:
                from PIL import Image
                with Image.open(temporary) as decoded:
                    decoded.verify()
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    
    def generate_batch(
        self,
        prompts: List[str],
        **kwargs
    ) -> List[str]:
        """
        批量生成图像
        
        Args:
            prompts: 提示词列表
            **kwargs: 其他参数（传递给 generate_image）
            
        Returns:
            生成的图像文件路径列表
            
        Raises:
            ComfyUIError: 如果生成失败
        """
        if not prompts:
            raise ValueError("提示词列表不能为空")
        
        logger.info(f"开始批量生成图像: {len(prompts)} 张")
        
        image_paths = []
        
        for i, prompt in enumerate(prompts):
            try:
                logger.info(f"生成第 {i + 1}/{len(prompts)} 张图像...")
                
                image_path = self.generate_image(prompt=prompt, **kwargs)
                image_paths.append(image_path)
                
            except (ComfyUIWaitTimeout, ComfyUIRecoverableWaitTimeout):
                raise
            except Exception as e:
                logger.error(f"生成第 {i + 1} 张图像失败: {e}")
                # 继续生成其他图像
                image_paths.append(None)
        
        success_count = sum(1 for p in image_paths if p is not None)
        logger.info(f"批量生成完成: {success_count}/{len(prompts)} 张成功")
        
        return image_paths
    
    def __del__(self):
        """
        析构函数，关闭 HTTP 客户端
        """
        try:
            if hasattr(self, 'client'):
                self.client.close()
        except Exception:
            pass


# 全局 ComfyUI 服务实例（单例模式）
_comfyui_service_instance: Optional[ComfyUIService] = None


def get_comfyui_service() -> ComfyUIService:
    """
    获取全局 ComfyUI 服务实例（单例模式）
    
    Returns:
        ComfyUI 服务实例
        
    Raises:
        ComfyUIError: 如果服务初始化失败
    """
    global _comfyui_service_instance
    
    if _comfyui_service_instance is None:
        try:
            _comfyui_service_instance = ComfyUIService()
            logger.info("全局 ComfyUI 服务实例创建成功")
            
        except Exception as e:
            logger.error(f"创建全局 ComfyUI 服务实例失败: {e}")
            raise ComfyUIError(f"ComfyUI 服务初始化失败: {e}") from e
    
    return _comfyui_service_instance


def cleanup_comfyui_service():
    """
    清理全局 ComfyUI 服务实例
    
    用于应用关闭时释放资源
    """
    global _comfyui_service_instance
    
    if _comfyui_service_instance is not None:
        try:
            del _comfyui_service_instance
            _comfyui_service_instance = None
            logger.info("全局 ComfyUI 服务实例已清理")
        except Exception as e:
            logger.error(f"清理全局 ComfyUI 服务实例失败: {e}")
