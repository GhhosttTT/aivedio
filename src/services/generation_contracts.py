"""Dependency-free requests, results, and errors for generation engines."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Callable, Dict, Optional, Protocol


class GenerationProviderError(Exception):
    """Raised when a generation provider cannot fulfill a request."""


class GenerationCancelledError(GenerationProviderError):
    """Raised when an in-flight provider request is cancelled by the user."""


class GenerationProviderName(str, Enum):
    LOCAL_COMFYUI = "local_comfyui"
    LOCAL_OMNI = "local_omni"
    JIMENG_API = "jimeng_api"
    KLING_API = "kling_api"
    HAILUO_API = "hailuo_api"
    HTTP_VIDEO_API = "http_video_api"
    SEEDANCE_API = "seedance_api"
    HYBRID = "hybrid"


@dataclass
class ImageGenerationRequest:
    prompt: str
    output_path: str
    negative_prompt: Optional[str] = None
    width: int = 1024
    height: int = 576
    steps: int = 28
    cfg_scale: float = 6.0
    seed: int = -1
    reference_image: Optional[str] = None
    use_ipadapter: bool = False
    scene_type: Optional[str] = None
    quality_mode: Optional[str] = None
    optimization_mode: Optional[str] = None
    character_references: Optional[list[dict]] = None
    spatial_plan: Optional[dict] = None
    spatial_control_references: Optional[dict] = None
    spatial_asset_pack: Optional[dict] = None


@dataclass
class VideoGenerationRequest:
    prompt: str
    output_path: str
    negative_prompt: Optional[str] = None
    reference_image: Optional[str] = None
    end_image: Optional[str] = None
    # Frame-indexed local conditioning, for example LTX multi-keyframe graphs.
    # Each item carries path, frame_index, strength and a semantic role.
    keyframe_images: Optional[list[dict]] = None
    # Seedance-style multimodal references. ``reference_image`` remains as a
    # backwards-compatible shortcut for local ComfyUI/SVD workflows.
    reference_images: Optional[list[str]] = None
    continuity_reference_image: Optional[str] = None
    reference_videos: Optional[list[str]] = None
    reference_audios: Optional[list[str]] = None
    audio_path: Optional[str] = None
    generate_audio: bool = False
    return_last_frame: Optional[bool] = None
    camera_fixed: Optional[bool] = None
    watermark: Optional[bool] = None
    output_format: Optional[str] = None
    resolution: Optional[str] = None
    model: Optional[str] = None
    workflow_path: Optional[str] = None
    bindings_path: Optional[str] = None
    local_engine_route: Optional[dict] = None
    request_mode: Optional[str] = None
    draft: Optional[bool] = None
    draft_task_id: Optional[str] = None
    multi_shot: bool = False
    extend_video: Optional[str] = None
    shot_plan: Optional[dict] = None
    duration_seconds: float = 5.0
    # The product target is mobile short-drama delivery. Callers can still
    # explicitly request landscape or square output for other workflows.
    aspect_ratio: str = "9:16"
    width: int = 768
    height: int = 1344
    fps: int = 8
    seed: int = -1
    motion_bucket_id: int = 127
    noise_aug_strength: float = 0.02
    quality_mode: Optional[str] = None
    repair_action: Optional[str] = None
    quality_pipeline: Optional[dict] = None
    local_task_id: Optional[int | str] = None
    resume_from_task_id: Optional[int | str] = None
    progress_callback: Optional[Callable[[int, str], None]] = None
    cancellation_check: Optional[Callable[[], bool]] = None


@dataclass
class GenerationResult:
    provider: str
    output_path: str
    asset_type: str
    metadata: Dict[str, object]


class GenerationProvider(Protocol):
    name: GenerationProviderName

    def generate_image(self, request: ImageGenerationRequest) -> GenerationResult:
        ...

    def generate_video(self, request: VideoGenerationRequest) -> GenerationResult:
        ...
