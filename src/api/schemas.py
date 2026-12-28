"""
API 请求和响应模型

使用 Pydantic 定义 API 的请求和响应数据结构
"""

from typing import Optional, List
from datetime import datetime
from pydantic import BaseModel, Field, field_validator
from src.models.shot_specification import MotionTrack, ShotSpecification


# ==================== 项目相关模型 ====================

class ProjectCreate(BaseModel):
    """
    创建项目请求模型
    """
    name: str = Field(..., min_length=1, max_length=100, description="项目名称")
    description: Optional[str] = Field(None, max_length=500, description="项目描述")
    theme: Optional[str] = Field(None, max_length=200, description="剧本主题")
    outline: Optional[str] = Field(None, max_length=1000, description="剧本大纲")
    
    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        """
        验证项目名称
        
        不允许包含特殊字符
        """
        if not v.strip():
            raise ValueError("项目名称不能为空")
        
        # 检查是否包含非法字符
        invalid_chars = ['/', '\\', ':', '*', '?', '"', '<', '>', '|']
        for char in invalid_chars:
            if char in v:
                raise ValueError(f"项目名称不能包含字符: {char}")
        
        return v.strip()


class ProjectUpdate(BaseModel):
    """
    更新项目请求模型
    """
    name: Optional[str] = Field(None, min_length=1, max_length=100, description="项目名称")
    description: Optional[str] = Field(None, max_length=500, description="项目描述")
    theme: Optional[str] = Field(None, max_length=200, description="剧本主题")
    outline: Optional[str] = Field(None, max_length=1000, description="剧本大纲")
    status: Optional[str] = Field(None, description="项目状态")
    
    @field_validator("name")
    @classmethod
    def validate_name(cls, v: Optional[str]) -> Optional[str]:
        """
        验证项目名称
        """
        if v is None:
            return None
        
        if not v.strip():
            raise ValueError("项目名称不能为空")
        
        # 检查是否包含非法字符
        invalid_chars = ['/', '\\', ':', '*', '?', '"', '<', '>', '|']
        for char in invalid_chars:
            if char in v:
                raise ValueError(f"项目名称不能包含字符: {char}")
        
        return v.strip()


class CharacterResponse(BaseModel):
    """
    角色响应模型
    """
    model_config = {"from_attributes": True}
    
    id: int
    name: str
    description: Optional[str] = None
    personality: Optional[str] = None
    appearance: Optional[str] = None


class CharacterCreate(BaseModel):
    """
    创建角色请求模型
    """
    name: str = Field(..., min_length=1, max_length=100, description="角色名称")
    description: Optional[str] = Field(None, max_length=500, description="角色描述")
    personality: Optional[str] = Field(None, max_length=200, description="角色性格")
    appearance: Optional[str] = Field(None, max_length=500, description="角色外貌")


class CharacterUpdate(BaseModel):
    """更新角色圣经资料；改动后需重新审核相关资产。"""
    name: Optional[str] = Field(None, min_length=1, max_length=100, description="角色名称")
    description: Optional[str] = Field(None, max_length=500, description="角色描述")
    personality: Optional[str] = Field(None, max_length=200, description="角色性格")
    appearance: Optional[str] = Field(None, max_length=500, description="角色外貌")


class CharacterReferenceResponse(BaseModel):
    """
    角色参考图像响应模型
    """
    id: int
    character_id: int
    image_path: str
    description: Optional[str] = None


class CharacterIdentityPlanRequest(BaseModel):
    """
    角色身份方案请求
    """
    target_languages: List[str] = Field(default_factory=lambda: ["zh", "en", "ja", "ko", "es", "pt", "ar", "id", "th", "vi"])
    update_character: bool = Field(True, description="是否写回角色外貌设定")


class CharacterIdentityPlanResponse(BaseModel):
    """
    角色身份方案响应
    """
    character_id: int
    identity_spec: dict
    prompt_pack: dict
    distinctiveness: dict


class CharacterIdentityScoreRequest(BaseModel):
    """
    结构化五官评分请求
    """
    observed_spec: dict = Field(..., description="从模型输出或人工标注得到的五官结构")


class CharacterIdentityScoreResponse(BaseModel):
    """
    结构化五官评分响应
    """
    character_id: int
    status: str
    average: float
    scores: dict
    limitation: str


class CharacterIdentityImageScoreRequest(BaseModel):
    """Score a project-owned, registered reference image with the local VLM."""
    reference_path: str = Field(..., min_length=1, max_length=2000)


class CharacterIdentityImageScoreResponse(CharacterIdentityScoreResponse):
    reference_path: str
    image_sha256: str
    observed_spec: dict
    observation_evidence: str


class CharacterReferenceGenerateRequest(BaseModel):
    """
    自动生成角色定妆参考图
    """
    count: int = Field(3, ge=1, le=8, description="候选参考图数量")


class CharacterReferenceGenerateResponse(BaseModel):
    """
    自动定妆响应
    """
    character_id: int
    reference: CharacterReferenceResponse
    candidate_images: List[str] = []
    quality_report: dict


class CharacterAssetFreezeRequest(BaseModel):
    """
    冻结角色定妆资产包
    """
    notes: Optional[str] = Field(None, max_length=500, description="人工定妆备注")
    voice_id: Optional[str] = Field(None, max_length=200, description="固定 TTS 声音 ID")
    voice_style: Optional[str] = Field(None, max_length=200, description="声音风格约束")
    voice_language: Optional[str] = Field(None, max_length=40, description="声音语言/地区")


class CharacterAssetPackResponse(BaseModel):
    """
    角色定妆资产包响应
    """
    character_id: int
    status: str
    asset_pack: dict
    turnaround: Optional[dict] = None


class CharacterTurnaroundAlbumFreezeRequest(BaseModel):
    """
    冻结角色生产级立体画册
    """
    views: dict = Field(..., description="front/three_quarter_left/three_quarter_right/side/back/full_body/expression_neutral/expression_intense 图片路径")
    notes: Optional[str] = Field(None, max_length=500, description="立体画册审核备注")


class CharacterTurnaroundAlbumResponse(BaseModel):
    """
    角色生产级立体画册响应
    """
    character_id: int
    status: str
    album: dict


class CharacterTurnaroundGenerateRequest(BaseModel):
    """
    自动生成角色生产级立体画册
    """
    count_per_view: int = Field(3, ge=1, le=8, description="每个视图生成的候选数量")
    freeze_album: bool = Field(False, description="生成后是否直接冻结生产级立体画册")


class CharacterTurnaroundGenerateResponse(BaseModel):
    """
    自动生成角色生产级立体画册响应
    """
    character_id: int
    selected_views: dict
    candidate_images: dict
    quality_reports: dict
    album: Optional[dict] = None


class SpatialAssetFreezeRequest(BaseModel):
    """
    冻结项目空间连续性资产包
    """
    notes: Optional[str] = Field(None, max_length=500, description="空间/机位审核备注")


class ContinuityAssetFreezeRequest(BaseModel):
    """冻结项目级道具、服装、伤势和场景状态合同。"""
    notes: Optional[str] = Field(None, max_length=500, description="连续性资产审核备注")


class VisualStyleFreezeRequest(BaseModel):
    """
    冻结项目视觉风格资产包
    """
    style_prompt: Optional[str] = Field(None, max_length=1200, description="统一画面风格正向约束")
    negative_prompt: Optional[str] = Field(None, max_length=1200, description="统一画面风格负向约束")
    notes: Optional[str] = Field(None, max_length=500, description="视觉风格审核备注")


class VisualStyleAssetPackResponse(BaseModel):
    """
    项目视觉风格资产包响应
    """
    project_id: int
    status: str
    asset_pack: dict


class SpatialAssetPackResponse(BaseModel):
    """
    项目空间连续性资产包响应
    """
    project_id: int
    status: str
    asset_pack: dict


class ContinuityAssetPackResponse(BaseModel):
    project_id: int
    status: str
    asset_pack: dict


class WorkflowProfileFreezeRequest(BaseModel):
    """
    冻结分镜图和所选视频引擎的生产配置
    """
    provider: Optional[str] = Field(None, max_length=64)
    capabilities: dict = Field(default_factory=dict, description="生产能力声明，缺省按全部必需能力开启")
    notes: Optional[str] = Field(None, max_length=500, description="workflow 审核备注")


class WorkflowProfileResponse(BaseModel):
    """
    ComfyUI 生产 workflow profile 响应
    """
    status: str
    profile: dict


class StoryRoomApprovalRequest(BaseModel):
    """Approve a passing story-room report for the current script snapshot."""
    notes: Optional[str] = Field(None, max_length=1000, description="故事房审批备注")


class StoryRoomApprovalResponse(BaseModel):
    project_id: int
    status: str
    approval: dict


class SceneResponse(BaseModel):
    """
    分镜响应模型
    """
    model_config = {"from_attributes": True}
    
    id: int
    scene_number: int
    shot_spec: Optional[ShotSpecification] = None
    location: Optional[str] = None
    time_period: Optional[str] = None
    characters: Optional[str] = None
    character_name: Optional[str] = None  # 允许为空，某些分镜可能没有角色
    dialogue: Optional[str] = None  # 允许为空，某些分镜可能没有对话
    visual_description: str
    image_prompt: Optional[str] = None
    duration: Optional[float] = None
    image_path: Optional[str] = None
    video_path: Optional[str] = None
    audio_path: Optional[str] = None
    subtitle_path: Optional[str] = None

    @field_validator("shot_spec", mode="before")
    @classmethod
    def normalize_shot_spec(cls, value):
        # ORM JSON values are dictionaries. Generic mocks/proxies may expose a
        # synthetic attribute tree that must not be serialized as a real spec.
        if value is None or isinstance(value, (dict, ShotSpecification)):
            return value
        return None


class ProjectResponse(BaseModel):
    """
    项目响应模型
    """
    model_config = {"from_attributes": True}
    
    id: int
    name: str
    description: Optional[str] = None
    theme: Optional[str] = None
    outline: Optional[str] = None
    script: Optional[str] = None
    final_video_path: Optional[str] = None
    status: str
    created_at: datetime
    updated_at: datetime
    characters: List[CharacterResponse] = []
    scenes: List[SceneResponse] = []
    draft_ready: bool = False
    draft_missing_scenes: List[int] = []
    draft_expired_scenes: List[int] = []


class ProjectListResponse(BaseModel):
    """
    项目列表响应模型
    """
    total: int
    page: int
    page_size: int
    projects: List[ProjectResponse]


# ==================== 剧本生成相关模型 ====================

class GenerateScriptRequest(BaseModel):
    """
    生成剧本请求模型（增强版，支持章节结构）
    """
    theme: Optional[str] = Field(None, max_length=200, description="剧本主题")
    outline: Optional[str] = Field(None, max_length=1000, description="剧本大纲")
    num_scenes: int = Field(16, ge=5, le=50, description="分镜数量（默认 16）")
    num_characters: int = Field(2, ge=1, le=10, description="角色数量（默认 2）")
    style: str = Field("现代都市", max_length=50, description="风格偏好（默认'现代都市'）")
    num_chapters: int = Field(3, ge=1, le=10, description="章节数量（默认 3，新增）")
    temperature: float = Field(0.7, ge=0.0, le=2.0, description="LLM 温度参数（默认 0.7）")
    max_tokens: int = Field(8192, ge=1024, le=16384, description="最大生成 token 数（默认 8192）")
    
    @field_validator("theme", "outline")
    @classmethod
    def validate_not_both_empty(cls, v: Optional[str], info) -> Optional[str]:
        """
        验证主题和大纲至少有一个非空
        """
        # 这个验证会在 model_validator 中处理
        return v
    
    @classmethod
    def model_validate(cls, obj):
        """
        模型级别验证
        """
        instance = super().model_validate(obj)
        
        # 检查主题和大纲至少有一个非空
        theme = instance.theme
        outline = instance.outline
        
        if (not theme or not theme.strip()) and (not outline or not outline.strip()):
            raise ValueError("主题和大纲至少需要提供一个")
        
        return instance


class RegenerateSceneRequest(BaseModel):
    """
    重新生成分镜请求模型
    """
    scene_number: int = Field(..., ge=1, description="分镜编号")
    new_description: Optional[str] = Field(None, min_length=1, max_length=1500)


class SceneUpdate(BaseModel):
    previous_union_control: Optional[str] = Field(None, max_length=10)
    previous_motion_reference_video: Optional[str] = Field(None, max_length=1000)
    previous_motion_tracks: Optional[List[MotionTrack]] = Field(None, max_length=8)
    shot_spec: Optional[ShotSpecification] = None
    visual_description: str = Field(..., min_length=1, max_length=1500)
    dialogue: Optional[str] = Field(None, max_length=2000)
    character_name: Optional[str] = Field(None, max_length=100)
    characters: Optional[List[str]] = Field(
        None,
        max_length=10,
        description="镜头中可见的角色名称；传入空数组表示空镜/无人物镜头",
    )


class ShotDecompositionRequest(BaseModel):
    dry_run: bool = Field(True, description="仅预览拆解方案；false 时原子化应用并使旧素材失效")


class RepairSceneRequest(BaseModel):
    scene_number: int = Field(..., ge=1, description="需要返工的分镜编号")
    action: str = Field(..., min_length=1, max_length=100, description="返工队列中的动作")
    video_render_mode: Optional[str] = Field(None, description="本地视频预览模式")
    provider: Optional[str] = Field(None, description="本次返工使用的视频引擎")


class RepairQueueAutoRunRequest(BaseModel):
    max_actions: int = Field(5, ge=1, le=20, description="本次最多提交的自动返工任务数")
    dry_run: bool = Field(False, description="只返回将要提交的计划，不真正创建任务")
    action: Optional[str] = Field(None, min_length=1, max_length=100, description="只执行指定的自动返工动作")


class RepairQueueAutoRunResponse(BaseModel):
    project_id: int
    status: str
    dry_run: bool
    submitted: List[dict] = Field(default_factory=list)
    skipped: List[dict] = Field(default_factory=list)
    considered: List[dict] = Field(default_factory=list)
    cycle_id: Optional[str] = None


class HumanReviewDecisionRequest(BaseModel):
    report_key: str = Field(..., min_length=1, max_length=200)
    decision: str = Field(..., pattern="^(approved|rejected)$")
    note: str = Field("", max_length=1000)


# ==================== 任务相关模型 ====================

class ProductionTaskResponse(BaseModel):
    """
    生产任务响应模型
    """
    task_id: str
    project_id: int
    status: str
    progress: float
    current_step: str
    total_steps: int
    created_at: datetime
    updated_at: datetime
    error_message: Optional[str] = None


class TaskStatusResponse(BaseModel):
    """
    任务状态响应模型
    """
    task_id: str
    status: str
    progress: float
    current_step: str
    result: Optional[dict] = None
    error: Optional[str] = None
    # Live external-provider telemetry. These fields are intentionally
    # separate from the database progress counter: a provider may be polling
    # one long-running shot while the production task remains on one step.
    provider_progress: Optional[float] = None
    provider_stage: Optional[str] = None
    provider_state: Optional[str] = None
    provider_task_id: Optional[str] = None
    provider_request_submitted: Optional[bool] = None
    provider_status: Optional[str] = None
    provider_error: Optional[str] = None
    production_options: Optional[dict] = None


# ==================== 通用响应模型 ====================

class MessageResponse(BaseModel):
    """
    通用消息响应模型
    """
    message: str
    detail: Optional[str] = None


class ErrorResponse(BaseModel):
    """
    错误响应模型
    """
    error: str
    detail: str
    path: str
