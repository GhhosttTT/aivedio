"""
应用配置模块

从环境变量加载配置
"""
from pydantic_settings import BaseSettings
from pydantic import ConfigDict


class Settings(BaseSettings):
    """应用配置"""

    model_config = ConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    def __repr_args__(self):
        # Exception messages (including pytest attribute errors) may print the settings object.
        return ((name, value) for name, value in super().__repr_args__()
                if name and not name.endswith(("_KEY", "_TOKEN", "_PASSWORD", "_URL", "_ENDPOINT")))

    # Runtime profile controls production-only safety checks at application startup.
    ENVIRONMENT: str = "development"

    # 数据库配置
    DATABASE_URL: str = "sqlite:///./short_drama.db"

    # Redis 配置
    REDIS_URL: str = "redis://localhost:6379/0"

    # Celery 配置
    CELERY_BROKER_URL: str = "redis://localhost:6379/1"
    CELERY_RESULT_BACKEND: str = "redis://localhost:6379/2"
    CELERY_WORKER_CONCURRENCY: int = 1

    # LLM 配置
    LLM_MODEL_PATH: str = "./models/qwen2.5-14b-instruct-q4_k_m.gguf"
    LLM_USE_API: bool = False
    LLM_N_GPU_LAYERS: int = 20
    LLM_N_CTX: int = 4096
    LLM_N_THREADS: int = 8

    # Optional offline face evidence for single-character reaction shots.
    FACE_IDENTITY_AUDIT_ENABLED: bool = False
    FACE_IDENTITY_REPAIR_ENABLED: bool = False
    FACE_IDENTITY_SWAPPER_PATH: str = ""
    FACE_IDENTITY_REPAIR_TIMEOUT_SECONDS: int = 900
    FACE_IDENTITY_RUNTIME: str = ""
    FACE_IDENTITY_MODEL_ROOT: str = ""
    FACE_IDENTITY_SAMPLE_COUNT: int = 12
    FACE_IDENTITY_MIN_SIMILARITY: float = 0.58
    FACE_IDENTITY_MIN_DETECTION_RATIO: float = 0.75
    FACE_IDENTITY_SAFE_MARGIN: float = 0.04
    FACE_IDENTITY_MIN_SAFE_FRAME_RATIO: float = 0.75
    FACE_IDENTITY_TIMEOUT_SECONDS: int = 300

    # ComfyUI 配置
    COMFYUI_BASE_URL: str = "http://127.0.0.1:8188"
    # Must match the mode used to launch the ComfyUI worker.
    COMFYUI_VRAM_MODE: str = "lowvram"
    COMFYUI_WORKFLOW_PATH: str = "./configs/comfyui_workflow_sdxl_production_12gb.json"
    COMFYUI_REFERENCE_WORKFLOW_PATH: str = "./configs/comfyui_workflow_sdxl_production_reference_12gb.json"
    # Optional input-image repair graph. Unlike the primary generation graph,
    # this graph must preserve the accepted frame and only inpaint detected defects.
    COMFYUI_IMAGE_REPAIR_WORKFLOW_PATH: str = ""
    COMFYUI_IMAGE_REPAIR_OUTPUT_NODE: str = ""
    # Slow semantic editors run only after candidate selection. A 12GB card
    # needs GGUF plus lowvram/offload; the registry keeps those model families
    # out of the SDXL seed-search worker until they are explicitly required.
    COMFYUI_IMAGE_EDIT_ENGINE_REGISTRY_PATH: str = ""
    COMFYUI_IMAGE_EDIT_ENGINE: str = "auto"
    COMFYUI_IMAGE_EDIT_ENABLED: bool = False
    LOCAL_IMAGE_EDIT_VRAM_BUDGET_GB: float = 12.0
    LOCAL_IMAGE_EDIT_ALLOW_CPU_OFFLOAD: bool = True
    # The bundled graph has two independent FaceID regions. Larger casts must
    # be split into reverse shots until a separately validated regional graph
    # is supplied.
    COMFYUI_MULTI_REFERENCE_WORKFLOW_PATH: str = "./configs/comfyui_workflow_sdxl_regional_two_character.json"
    COMFYUI_VIDEO_WORKFLOW_PATH: str = ""
    COMFYUI_WAN_VIDEO_WORKFLOW_PATH: str = ""
    COMFYUI_LTX_VIDEO_WORKFLOW_PATH: str = ""
    # Optional sidecar that maps logical controls to concrete node inputs in a
    # standard ComfyUI API workflow. When empty, <workflow>.bindings.json is used.
    COMFYUI_VIDEO_BINDINGS_PATH: str = ""
    # Optional registry of local video workflows. When configured, each shot is
    # routed by required and preferred capabilities instead of one global graph.
    COMFYUI_VIDEO_ENGINE_REGISTRY_PATH: str = ""
    # Optional approved driving-video manifest used to resolve action shots
    # without silently treating the previous generated clip as motion control.
    LOCAL_MOTION_REFERENCE_LIBRARY_PATH: str = ""
    COMFYUI_VIDEO_OUTPUT_NODE: str = ""
    COMFYUI_PRODUCTION_PROFILE_PATH: str = "./configs/production_workflow_profile.json"
    COMFYUI_TIMEOUT: int = 900
    # After a prompt is accepted, allow a short local restart window but do
    # not keep Celery/UI jobs spinning for the full generation timeout when
    # ComfyUI has crashed or been killed by VRAM pressure.
    COMFYUI_UNAVAILABLE_GRACE_SECONDS: int = 30
    COMFYUI_UNAVAILABLE_MAX_FAILURES: int = 5
    GENERATION_WIDTH: int = 768
    GENERATION_HEIGHT: int = 1344
    GENERATION_STEPS: int = 40
    GENERATION_CFG: float = 6.0
    # Video diffusion has a different quality/speed envelope than SDXL image
    # sampling. Do not reuse the image sampler's 40 steps on a 12GB GPU.
    GENERATION_VIDEO_STEPS: int = 8
    GENERATION_VIDEO_CFG: float = 5.0
    # Native local video canvas. It is upscaled to the delivery canvas during
    # post-processing, which keeps Wan/LTX usable on a 12GB card.
    GENERATION_VIDEO_WIDTH: int = 320
    GENERATION_VIDEO_HEIGHT: int = 576
    WAN_DETAIL_ENABLED: bool = False

    def video_sampling(self, workflow: str | None) -> tuple[int, int, int]:
        from pathlib import Path

        path = workflow or self.COMFYUI_VIDEO_WORKFLOW_PATH
        if self.WAN_DETAIL_ENABLED and Path(path).name == "comfyui_workflow_wan22_ti2v_5b.json":
            return 448, 800, 16
        return self.GENERATION_VIDEO_WIDTH, self.GENERATION_VIDEO_HEIGHT, self.GENERATION_VIDEO_STEPS

    GENERATION_STEP_VARIATION: int = 0  # 新增：Steps变化量，0表示固定
    GENERATION_CFG_VARIATION: float = 0.0  # 新增：CFG变化量，0表示固定
    GENERATION_IMAGE_CANDIDATES: int = 5
    GENERATION_IMAGE_REFINEMENT_PASSES: int = 2
    GENERATION_MAX_IMAGE_CANDIDATES: int = 12
    # Reject near-identical images within one search pass and keep drawing
    # until the requested number of useful candidates or the attempt cap.
    GENERATION_IMAGE_DEDUP_ENABLED: bool = True
    GENERATION_IMAGE_DEDUP_HAMMING_DISTANCE: int = 4
    GENERATION_IMAGE_DEDUP_COLOR_DISTANCE: float = 12.0
    GENERATION_IMAGE_MAX_ATTEMPT_MULTIPLIER: float = 2.0
    GENERATION_IMAGE_DIVERSITY_SEARCH_ENABLED: bool = True
    GENERATION_MIN_QUALITY_PASSES: int = 2
    GENERATION_REPAIR_IMAGE_CANDIDATE_MULTIPLIER: float = 1.5
    GENERATION_REPAIR_EXTRA_REFINEMENT_PASSES: int = 1
    GENERATION_IMAGE_MIN_SCORE: float = 4.0
    GENERATION_IMAGE_IDENTITY_MIN_SCORE: float = 4.0
    GENERATION_CHARACTER_DISTINCTIVENESS_MIN_SCORE: float = 4.0
    GENERATION_IMAGE_PLATFORM_MIN_SCORE: float = 4.1
    GENERATION_IMAGE_AESTHETIC_FEATURE_MIN_SCORE: float = 4.0
    GENERATION_TURNAROUND_FEATURE_MIN_SCORE: float = 4.0
    GENERATION_REQUIRE_IMAGE_REVIEW: bool = True
    GENERATION_IMAGE_POSTPROCESS_COMMAND: str = ""
    GENERATION_REQUIRE_IMAGE_POSTPROCESS: bool = False
    GENERATION_IMAGE_POSTPROCESS_TIMEOUT_SECONDS: int = 1800
    GENERATION_IMAGE_REPAIR_DEFAULT_DENOISE: float = 0.24
    GENERATION_IMAGE_REPAIR_DEFAULT_STEPS: int = 22
    GENERATION_IMAGE_REPAIR_DEFAULT_CFG: float = 5.0
    GENERATION_IMAGE_EDIT_DEFAULT_DENOISE: float = 1.0
    GENERATION_IMAGE_EDIT_DEFAULT_STEPS: int = 20
    GENERATION_IMAGE_EDIT_DEFAULT_CFG: float = 2.5
    GENERATION_BLOCK_COMPLEX_SHOTS: bool = False
    GENERATION_QUALITY_PROMPT_APPEND: str = "clean cinematic composition, coherent anatomy, readable main action, balanced lighting, polished short-drama keyframe"
    GENERATION_QUALITY_NEGATIVE_APPEND: str = "amateur snapshot, dull composition, muddy lighting, deformed face, deformed hands, broken fingers, extra people, random text, logo, watermark, bad crop, messy background"
    GENERATION_ENABLE_PROMPT_OPTIMIZATION: bool = True
    GENERATION_ENABLE_PARAMETER_OPTIMIZATION: bool = True

    # IP-Adapter FaceID配置
    FACEID_WEIGHT: float = 0.85
    FACEID_START_AT: float = 0.0
    FACEID_END_AT: float = 1.0

    # FaceDetailer配置
    FACE_DETAILER_ENABLED: bool = False
    FACE_DETAILER_TARGET: str = "face, eyes"
    FACE_DETAILER_GUIDE_SIZE: int = 768
    FACE_DETAILER_MAX_SIZE: int = 1024
    FACE_DETAILER_STEPS: int = 22
    FACE_DETAILER_CFG: float = 5.0
    FACE_DETAILER_SAMPLER: str = "dpmpp_2m_sde"
    FACE_DETAILER_SCHEDULER: str = "karras"
    FACE_DETAILER_DENOISE: float = 0.24
    FACE_DETAILER_FACEID_WEIGHT: float = 0.35
    FACE_DETAILER_FACEID_END_AT: float = 0.65

    # 提示词后缀配置
    POSITIVE_PROMPT_SUFFIX: str = ""
    NEGATIVE_PROMPT_SUFFIX: str = ""

    LOCAL_REVIEW_BACKEND: str = "llama_cpp"
    LOCAL_REVIEW_BASE_URL: str = "http://127.0.0.1:8080/v1"
    LOCAL_REVIEW_MODEL: str = "local-vlm"
    LOCAL_REVIEW_TIMEOUT: int = 300
    LOCAL_REVIEW_PROBE_TIMEOUT: float = 2.0

    # SVD 配置
    SVD_MODEL_PATH: str = "./models/stable-video-diffusion-img2vid-xt"
    SVD_NUM_FRAMES: int = 25
    SVD_FPS: int = 8
    GENERATION_VIDEO_CANDIDATES: int = 4
    GENERATION_VIDEO_REFINEMENT_PASSES: int = 2
    GENERATION_MAX_VIDEO_CANDIDATES: int = 8
    GENERATION_VIDEO_DEDUP_ENABLED: bool = True
    GENERATION_VIDEO_DEDUP_AVERAGE_HAMMING_DISTANCE: float = 6.0
    GENERATION_VIDEO_DEDUP_MOTION_ENERGY_DELTA: float = 1.5
    GENERATION_VIDEO_DEDUP_DURATION_DELTA_SECONDS: float = 0.25
    GENERATION_VIDEO_MAX_ATTEMPT_MULTIPLIER: float = 1.5
    GENERATION_REPAIR_VIDEO_CANDIDATE_MULTIPLIER: float = 1.5
    GENERATION_VIDEO_MIN_SCORE: float = 4.0
    GENERATION_VIDEO_IDENTITY_MIN_SCORE: float = 4.0
    GENERATION_CHARACTER_IDENTITY_MIN_SCORE: float = 4.0
    GENERATION_CHARACTER_IDENTITY_MAX_SCORE_SPREAD: float = 1.5
    GENERATION_CHARACTER_IDENTITY_MIN_OBSERVATIONS: int = 2
    GENERATION_VIDEO_TEMPORAL_MIN_SCORE: float = 4.0
    GENERATION_VIDEO_CHARACTER_DISTINCTIVENESS_MIN_SCORE: float = 4.0
    GENERATION_VIDEO_PERFORMANCE_MIN_SCORE: float = 4.0
    GENERATION_VIDEO_PLATFORM_MIN_SCORE: float = 4.1
    GENERATION_VIDEO_TECHNICAL_MIN_SCORE: float = 3.0
    # When a locked source/keyframe is available, reject obvious opening-frame drift.
    GENERATION_VIDEO_START_FRAME_REFERENCE_MIN_SCORE: float = 2.5
    # When an end-frame target is generated, reject clips that do not converge to it.
    GENERATION_VIDEO_END_FRAME_REFERENCE_MIN_SCORE: float = 2.5
    GENERATION_VIDEO_KEYFRAME_REFERENCE_MIN_SCORE: float = 2.5
    # Project-level continuity audit floor for a clip's opening frame versus the prior shot tail.
    GENERATION_VIDEO_CONTINUITY_REFERENCE_MIN_SCORE: float = 2.0
    # Minimum decoded audio/activity correlation when a candidate carries audio.
    GENERATION_VIDEO_AUDIO_VISUAL_ALIGNMENT_MIN_SCORE: float = 2.5
    # Minimum temporal motion-trajectory adherence for driven animation models.
    GENERATION_VIDEO_DRIVING_MOTION_MIN_SCORE: float = 2.8
    GENERATION_VIDEO_DRIVING_MOTION_MIN_DIRECTION_SIMILARITY: float = 0.15
    GENERATION_VIDEO_POSE_MODEL_PATH: str = "models/pose/rtmo-s.onnx"
    # Ignore small baseline score movement as measurement noise; larger drops block delivery.
    GENERATION_SEED_DANCE_BASELINE_REGRESSION_TOLERANCE: float = 0.05
    GENERATION_VIDEO_AESTHETIC_FEATURE_MIN_SCORE: float = 4.0
    GENERATION_REQUIRE_VIDEO_REVIEW: bool = True
    GENERATION_VIDEO_TARGET_SECONDS: float = 3.6
    GENERATION_VIDEO_PREVIEW_SECONDS: float = 3.6
    GENERATION_VIDEO_MAX_SECONDS: float = 6.0
    GENERATION_VIDEO_MODEL_FPS: int = 8
    GENERATION_VIDEO_MAX_FRAMES: int = 40
    GENERATION_VIDEO_MAX_FREEZE_SECONDS: float = 0.2
    GENERATION_VIDEO_MAX_STATIC_RUN_SECONDS: float = 1.8
    GENERATION_VIDEO_MAX_BLACK_SECONDS: float = 0.2
    GENERATION_VIDEO_MAX_BLACK_FRAME_RATIO: float = 0.05
    GENERATION_VIDEO_MIN_COMPARISON_SAMPLES: int = 4
    GENERATION_VIDEO_MIN_TEMPORAL_SAMPLES: int = 4
    # Mobile short-drama output should fill the target canvas; ``contain`` is
    # available for workflows that explicitly prefer letterboxing.
    GENERATION_VIDEO_FRAME_FIT_MODE: str = "cover"
    # Hard final-publish floors for obvious temporal instability. These are
    # deliberately stricter than the weighted technical score: a high average
    # must not hide visible flicker or cadence breaks in a finished shot.
    GENERATION_VIDEO_MAX_BRIGHTNESS_STEP_P95: float = 36.0
    GENERATION_VIDEO_MAX_MOTION_JITTER_RATIO: float = 1.5
    GENERATION_VIDEO_MAX_TEMPORAL_JUMP_RATIO: float = 0.35
    GENERATION_VIDEO_MAX_TEMPORAL_JUMP_P95: float = 0.75
    GENERATION_VIDEO_AUDIO_SYNC_TOLERANCE_SECONDS: float = 0.35
    GENERATION_VIDEO_DURATION_SYNC_TOLERANCE_SECONDS: float = 0.35
    GENERATION_VIDEO_BASELINE_MAX_DURATION_DELTA_SECONDS: float = 0.5
    GENERATION_VIDEO_BASELINE_MAX_FPS_DELTA: float = 2.0
    GENERATION_VIDEO_BASELINE_MAX_ASPECT_RATIO_DELTA: float = 0.08
    GENERATION_VIDEO_BASELINE_MAX_EXPOSURE_DELTA: float = 45.0
    GENERATION_VIDEO_BASELINE_MIN_VISUAL_STRUCTURE_SIMILARITY: float = 0.30
    GENERATION_VIDEO_BASELINE_MAX_AUDIO_PEAK_DELTA_DB: float = 12.0
    GENERATION_VIDEO_BASELINE_MAX_AUDIO_RMS_DELTA_DB: float = 12.0
    GENERATION_VIDEO_BLACK_PIXEL_LUMA_THRESHOLD: float = 12.0
    GENERATION_VIDEO_BLACK_PIXEL_RATIO_THRESHOLD: float = 0.98
    GENERATION_VIDEO_AUDIO_NEAR_SILENT_PEAK_DB: float = -55.0
    GENERATION_VIDEO_AUDIO_SILENCE_RATIO: float = 0.95
    GENERATION_VIDEO_AUDIO_CLIPPING_PEAK_DB: float = -0.1
    # Final mobile mixes should remain audible without pushing sustained
    # program material into an overly hot, fatiguing level.
    GENERATION_VIDEO_AUDIO_RMS_MIN_DB: float = -35.0
    GENERATION_VIDEO_AUDIO_RMS_MAX_DB: float = -8.0
    GENERATION_VIDEO_AUDIO_INTEGRATED_LUFS_MIN: float = -24.0
    GENERATION_VIDEO_AUDIO_INTEGRATED_LUFS_MAX: float = -12.0
    GENERATION_VIDEO_AUDIO_TRUE_PEAK_MAX_DB: float = -1.0
    GENERATION_EPISODE_STYLE_BRIGHTNESS_WARNING: float = 24.0
    GENERATION_EPISODE_STYLE_BRIGHTNESS_BLOCKER: float = 45.0
    GENERATION_EPISODE_STYLE_SATURATION_WARNING: float = 0.14
    GENERATION_EPISODE_STYLE_SATURATION_BLOCKER: float = 0.24
    GENERATION_EPISODE_STYLE_CONTRAST_WARNING: float = 28.0
    GENERATION_EPISODE_STYLE_CONTRAST_BLOCKER: float = 52.0
    GENERATION_EPISODE_STYLE_SHARPNESS_RATIO_WARNING: float = 2.2
    GENERATION_EPISODE_STYLE_SHARPNESS_RATIO_BLOCKER: float = 3.5
    GENERATION_EPISODE_STYLE_ASPECT_RATIO_WARNING: float = 0.08
    GENERATION_EPISODE_STYLE_ASPECT_RATIO_BLOCKER: float = 0.16
    GENERATION_VIDEO_DIALOGUE_PRELAP_SECONDS: float = 0.08
    GENERATION_VIDEO_OUTPUT_FPS: int = 24
    GENERATION_VIDEO_POSTPROCESS: bool = True
    GENERATION_ALLOW_SVD_PRODUCTION_FALLBACK: bool = False
    GENERATION_VIDEO_END_FRAME_ENABLED: bool = True
    # Optional local multi-keyframe conditioning. The configured ComfyUI graph
    # must bind keyframe_images/keyframe_indices (or keyframe_images_json).
    GENERATION_VIDEO_MID_KEYFRAME_ENABLED: bool = False
    GENERATION_VIDEO_MID_KEYFRAME_POSITION: float = 0.5
    GENERATION_VIDEO_MID_KEYFRAME_MIN_SECONDS: float = 3.0
    GENERATION_VIDEO_MAX_MID_KEYFRAMES: int = 2
    GENERATION_PREFER_NATIVE_VIDEO_AUDIO: bool = False
    SUBTITLE_MAX_READING_UNITS_PER_SECOND: float = 18.0
    GENERATION_RHYTHM_MIN_SHOT_SECONDS: float = 1.2
    GENERATION_RHYTHM_MAX_SILENT_SHOT_SECONDS: float = 6.0
    GENERATION_RHYTHM_MAX_DIALOGUE_MARGIN_SECONDS: float = 0.30
    GENERATION_RHYTHM_SAME_ROLE_WARNING_RUN: int = 3
    GENERATION_RHYTHM_MAX_HOOK_LATENCY_SECONDS: float = 8.0

    # TTS 配置
    TTS_API_KEY: str = ""
    TTS_BASE_URL: str = "https://mimo.xiaomi.com/api/v2/tts"

    # 源片出海译制配置
    LOCALIZATION_TARGET_LANGUAGES: str = "en,es,pt,ar,id,th,vi,ja,ko"
    LOCALIZATION_MAX_SOURCE_VIDEO_SIZE_MB: int = 2048
    SUBTITLE_REMOVAL_BACKEND: str = "manual_mask"
    OCCLUSION_REMOVAL_BACKEND: str = "detect_only"
    OCCLUSION_MASK_DETECTOR_COMMAND: str = ""
    OCCLUSION_AUTO_MASK_MIN_CONFIDENCE: float = 0.65
    OCCLUSION_MIN_QUALITY_SCORE: float = 0.92
    OCCLUSION_REMOVAL_TIMEOUT_SECONDS: int = 7200
    AUTO_VIDEO_INPAINT_COMMAND: str = ""
    PROPINTER_COMMAND: str = ""
    VSR_COMMAND: str = ""
    ASR_BACKEND: str = "faster_whisper"
    ASR_MODEL_PATH: str = "./models/faster-whisper-large-v3"
    ASR_MODEL_SIZE: str = "small"
    ASR_COMMAND: str = ""
    ASR_DEVICE: str = "cuda"
    ASR_COMPUTE_TYPE: str = "float16"
    ASR_LANGUAGE: str = "zh"
    ASR_TIMEOUT_SECONDS: int = 7200
    OCR_BACKEND: str = "disabled"
    OCR_COMMAND: str = ""
    OCR_MIN_CONFIDENCE: float = 0.55
    OCR_TIMEOUT_SECONDS: int = 7200
    OCR_ASR_MAX_GAP_SECONDS: float = 0.35
    TRANSLATION_BACKEND: str = "local_llm"
    TRANSLATION_COMMAND: str = ""
    TRANSLATION_TIMEOUT_SECONDS: int = 7200
    TRANSLATION_MAX_SEGMENTS_PER_BATCH: int = 30
    TRANSLATION_MAX_CONCURRENCY: int = 2
    DEEPSEEK_API_KEY: str = ""
    DEEPSEEK_BASE_URL: str = "https://api.deepseek.com"
    DEEPSEEK_MODEL: str = "deepseek-chat"
    DEEPSEEK_TIMEOUT_SECONDS: int = 120
    DEEPSEEK_MAX_RETRIES: int = 2
    DEEPSEEK_RETRY_BACKOFF_SECONDS: float = 1.0
    SUBTITLE_RENDER_FONT: str = "Arial"
    SUBTITLE_RENDER_FONT_SIZE: int = 38
    SUBTITLE_RENDER_MARGIN_V: int = 64
    SUBTITLE_RENDER_OUTLINE: int = 3
    SUBTITLE_RENDER_SHADOW: int = 1
    SUBTITLE_RENDER_BOLD: bool = True
    SUBTITLE_RENDER_TIMEOUT_SECONDS: int = 7200
    MODERATION_BACKEND: str = "rules"
    LOCALIZATION_CONCURRENCY: int = 1

    # AI 生成短剧质量配置
    GENERATION_PROVIDER: str = "local_comfyui"
    GENERATION_PRIMARY_PROVIDER: str = "jimeng_api"
    # In hybrid mode, low-value establishing shots can use the local engine;
    # dialogue, identity, and action shots stay on the primary provider.
    GENERATION_HYBRID_LOCAL_SHOT_ROLES: str = "establishing"
    GENERATION_QUALITY_PROFILE: str = "seed_dance_reference"
    COMFYUI_DEFAULT_WORKFLOW_TYPE: str = "juggernaut"
    # ``auto`` inspects the configured ComfyUI workflow. Production rejects
    # SVD and unknown engines because their quality envelope is too small for
    # final short-drama shots. Set this to an approved local model profile
    # only when the workflow actually loads that model.
    LOCAL_VIDEO_MODEL_PROFILE: str = "auto"
    LOCAL_VIDEO_MODEL: str = "auto"
    # Hard routing budget for the ComfyUI worker. Engines that declare a
    # higher minimum in the registry are excluded before a GPU job starts.
    LOCAL_VIDEO_VRAM_BUDGET_GB: float = 12.0
    LOCAL_OMNI_ENDPOINT: str = ""
    LOCAL_OMNI_API_KEY: str = ""
    LOCAL_OMNI_NATIVE_AUDIO: bool = True
    LOCAL_OMNI_TIMEOUT_SECONDS: int = 1800
    LOCAL_OMNI_POLL_INTERVAL_SECONDS: float = 2.0
    LOCAL_OMNI_MAX_POLLS: int = 900
    JIMENG_ENDPOINT: str = ""
    JIMENG_API_KEY: str = ""
    KLING_ENDPOINT: str = ""
    KLING_API_KEY: str = ""
    HAILUO_ENDPOINT: str = ""
    HAILUO_API_KEY: str = ""
    HTTP_VIDEO_ENDPOINT: str = ""
    HTTP_VIDEO_API_KEY: str = ""
    HTTP_VIDEO_STATUS_ENDPOINT: str = ""
    HTTP_VIDEO_RESULT_ENDPOINT: str = ""
    HTTP_VIDEO_CANCEL_ENDPOINT: str = ""
    HTTP_VIDEO_TIMEOUT_SECONDS: int = 1800
    HTTP_VIDEO_POLL_INTERVAL_SECONDS: float = 5.0
    HTTP_VIDEO_MAX_POLLS: int = 240
    HTTP_VIDEO_MAX_RETRIES: int = 2
    HTTP_VIDEO_RETRY_BACKOFF_SECONDS: float = 1.0
    HTTP_VIDEO_AUTH_HEADER: str = "Authorization"
    HTTP_VIDEO_AUTH_SCHEME: str = "Bearer"
    HTTP_VIDEO_NATIVE_AUDIO: bool = False
    HTTP_VIDEO_MULTI_SHOT: bool = False
    HTTP_VIDEO_MAX_REFERENCE_IMAGES: int = 9
    HTTP_VIDEO_MAX_REFERENCE_VIDEOS: int = 3
    HTTP_VIDEO_MAX_REFERENCE_AUDIOS: int = 3
    SEEDANCE_ENDPOINT: str = ""
    SEEDANCE_API_KEY: str = ""
    SEEDANCE_STATUS_ENDPOINT: str = ""
    SEEDANCE_RESULT_ENDPOINT: str = ""
    SEEDANCE_CANCEL_ENDPOINT: str = ""
    SEEDANCE_MODEL: str = "doubao-seedance-2-5-260628"
    # ``legacy`` keeps compatibility with generic gateways; ``ark_v3`` emits
    # Volcano Ark's native content[] request contract.
    SEEDANCE_API_FORMAT: str = "legacy"
    SEEDANCE_MEDIA_URL_TEMPLATE: str = ""
    SEEDANCE_REQUEST_MODE: str = "reference_to_video"
    # Production default; Draft mode still forces the native 480p preview.
    SEEDANCE_RESOLUTION: str = "1080p"
    SEEDANCE_TIMEOUT_SECONDS: int = 1800
    SEEDANCE_POLL_INTERVAL_SECONDS: float = 5.0
    SEEDANCE_MAX_POLLS: int = 240
    SEEDANCE_CALLBACK_URL: str = ""
    SEEDANCE_CALLBACK_SECRET: str = ""
    # Keep the public callback receiver authenticated by default. This is only
    # useful for local gateways that cannot attach a callback header.
    SEEDANCE_CALLBACK_ALLOW_UNSIGNED: bool = False
    SEEDANCE_MAX_RETRIES: int = 2
    SEEDANCE_RETRY_BACKOFF_SECONDS: float = 1.0
    SEEDANCE_AUTH_HEADER: str = "Authorization"
    SEEDANCE_AUTH_SCHEME: str = "Bearer"
    SEEDANCE_BITRATE_MODE: str = "high"
    SEEDANCE_CODEC: str = "H264"
    SEEDANCE_INCLUDE_EXPERIMENTAL_FIELDS: bool = False
    SEEDANCE_NATIVE_AUDIO: bool = True
    SEEDANCE_MULTI_SHOT: bool = True
    # False keeps each atomic scene at its planned duration while still
    # passing bounded previous/current/next continuity context. Enable only
    # when a caller intentionally owns a full 30-second sequence output.
    SEEDANCE_SEQUENCE_LEVEL_MULTI_SHOT: bool = False
    SEEDANCE_RETURN_LAST_FRAME: bool = True
    SEEDANCE_CAMERA_FIXED: bool = False
    SEEDANCE_WATERMARK: bool = False
    SEEDANCE_OUTPUT_FORMAT: str = "mp4"
    SEEDANCE_VALIDATE_OUTPUT: bool = True
    SEEDANCE_DRAFT: bool = False
    SEEDANCE_MULTI_SHOT_DURATION_SECONDS: int = 30
    # Seedance 2.0 defaults; raise to 30/10/10 only for a confirmed 2.5 gateway.
    SEEDANCE_MAX_REFERENCE_IMAGES: int = 9
    SEEDANCE_MAX_REFERENCE_VIDEOS: int = 3
    SEEDANCE_MAX_REFERENCE_AUDIOS: int = 3

    # 文件存储配置
    STORAGE_PATH: str = "./storage"
    MAX_STORAGE_SIZE_GB: int = 500

    # GPU 配置
    GPU_MEMORY_FRACTION: float = 0.95
    ENABLE_GPU_CACHE_CLEAR: bool = True

    # API 配置
    API_HOST: str = "0.0.0.0"
    API_PORT: int = 8000
    API_RELOAD: bool = False
    CORS_ORIGINS: str = "*"
    READINESS_REQUIRE_REDIS: bool = False

    # JWT 配置
    JWT_SECRET_KEY: str = "your-secret-key-change-this-in-production"
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRATION_HOURS: int = 24
    JWT_REFRESH_EXPIRATION_DAYS: int = 7

    # 速率限制配置
    API_RATE_LIMIT: str = "60/minute"
    # 仅当 API 确实位于可信反向代理之后时才信任 X-Forwarded-For，
    # 否则客户端可伪造该头绕过登录/注册限流。
    TRUST_X_FORWARDED_FOR: bool = False

    # 日志配置
    LOG_LEVEL: str = "INFO"
    # src/utils/logger.py reads LOG_FILE_PATH directly; keep the field name in sync.
    LOG_FILE_PATH: str = "./logs/app.log"


# 全局配置实例
settings = Settings()
