"""
角色管理 API 路由

提供角色的 CRUD 操作和参考图像管理功能
"""

from fastapi import APIRouter, HTTPException, status, Depends, UploadFile, File
from typing import List, Optional
from sqlalchemy.orm import Session
import os
from pathlib import Path
from uuid import uuid4

from src.api.dependencies import require_project_access
from src.api.schemas import (
    CharacterCreate,
    CharacterUpdate,
    CharacterIdentityPlanRequest,
    CharacterIdentityPlanResponse,
    CharacterIdentityScoreRequest,
    CharacterIdentityScoreResponse,
    CharacterIdentityImageScoreRequest,
    CharacterIdentityImageScoreResponse,
    CharacterAssetFreezeRequest,
    CharacterAssetPackResponse,
    CharacterTurnaroundAlbumFreezeRequest,
    CharacterTurnaroundAlbumResponse,
    CharacterTurnaroundGenerateRequest,
    CharacterTurnaroundGenerateResponse,
    CharacterResponse,
    CharacterReferenceGenerateRequest,
    CharacterReferenceGenerateResponse,
    CharacterReferenceResponse,
    MessageResponse
)
from src.database.session import get_db_session
from src.database.models import Character, Project
from src.services.character_service import get_character_manager
from src.services.character_identity_service import CharacterIdentityService, load_identity_spec
from src.services.character_reference_auto import CharacterReferenceAutoGenerator
from src.services.character_turnaround_album import CharacterTurnaroundAlbumService
from src.services.generation_review import GenerationReviewService, ReviewError, file_hash
from src.utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/api/projects/{project_id}/characters", tags=["角色管理"], dependencies=[Depends(require_project_access)])


@router.post("", response_model=CharacterResponse, status_code=status.HTTP_201_CREATED)
def create_character(
    project_id: int,
    character: CharacterCreate,
    db_session: Session = Depends(get_db_session)
):
    """
    创建新角色
    
    Args:
        project_id: 项目ID
        character: 角色创建请求
        db_session: 数据库会话
    
    Returns:
        创建的角色信息
    """
    try:
        logger.info(f"创建角色: project_id={project_id}, name={character.name}")
        
        # 检查项目是否存在
        project = db_session.query(Project).filter(Project.id == project_id).first()
        if not project:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"项目不存在: {project_id}"
            )
        
        # 创建角色
        db_character = Character(
            project_id=project_id,
            name=character.name,
            description=character.description,
            personality=character.personality,
            appearance=character.appearance
        )
        
        db_session.add(db_character)
        db_session.commit()
        db_session.refresh(db_character)
        
        logger.info(f"角色创建成功: id={db_character.id}")
        return db_character
    
    except HTTPException:
        raise
    except Exception as e:
        db_session.rollback()
        logger.error(f"创建角色失败: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="创建角色时发生错误"
        )


@router.get("", response_model=List[CharacterResponse])
def list_characters(
    project_id: int,
    db_session: Session = Depends(get_db_session)
):
    """
    获取项目的所有角色
    
    Args:
        project_id: 项目ID
        db_session: 数据库会话
    
    Returns:
        角色列表
    """
    try:
        logger.info(f"获取角色列表: project_id={project_id}")
        
        characters = db_session.query(Character).filter(
            Character.project_id == project_id
        ).all()
        
        return characters
    
    except Exception as e:
        logger.error(f"获取角色列表失败: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="获取角色列表时发生错误"
        )


@router.get("/{character_id}", response_model=CharacterResponse)
def get_character(
    project_id: int,
    character_id: int,
    db_session: Session = Depends(get_db_session)
):
    """
    获取角色详情
    
    Args:
        project_id: 项目ID
        character_id: 角色ID
        db_session: 数据库会话
    
    Returns:
        角色详细信息
    """
    try:
        logger.info(f"获取角色详情: character_id={character_id}")
        
        character = db_session.query(Character).filter(
            Character.id == character_id,
            Character.project_id == project_id
        ).first()
        
        if not character:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"角色不存在: {character_id}"
            )
        
        return character
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取角色详情失败: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="获取角色详情时发生错误"
        )


@router.patch("/{character_id}", response_model=CharacterResponse)
def update_character(
    project_id: int,
    character_id: int,
    character_update: CharacterUpdate,
    db_session: Session = Depends(get_db_session),
):
    """更新角色圣经资料；资产包会在就绪检查时被标记为 stale。"""
    character = db_session.query(Character).filter(
        Character.id == character_id,
        Character.project_id == project_id,
    ).first()
    if not character:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"角色不存在: {character_id}")
    changes = character_update.model_dump(exclude_unset=True)
    if "name" in changes:
        changes["name"] = changes["name"].strip()
        if not changes["name"]:
            raise HTTPException(status_code=422, detail="角色名称不能为空")
    for field, value in changes.items():
        setattr(character, field, value)
    db_session.commit()
    db_session.refresh(character)
    return character


@router.post("/{character_id}/identity-plan", response_model=CharacterIdentityPlanResponse)
def plan_character_identity(
    project_id: int,
    character_id: int,
    request: CharacterIdentityPlanRequest,
    db_session: Session = Depends(get_db_session)
):
    """
    生成 Seedance 类工作流需要的角色身份锚点、跨语言提示词和差异度报告。
    """
    try:
        character = db_session.query(Character).filter(
            Character.id == character_id,
            Character.project_id == project_id
        ).first()
        if not character:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"角色不存在: {character_id}")

        service = CharacterIdentityService()
        all_characters = db_session.query(Character).filter(Character.project_id == project_id).all()
        existing_specs = [
            spec for item in all_characters
            if item.id != character_id
            for spec in [load_identity_spec(item.visual_description)]
            if spec
        ]
        current_spec = load_identity_spec(character.visual_description)
        # An explicit update request is a re-plan, not a read operation. This
        # matters when the script's casting anchors changed after an earlier
        # generic identity bible was saved.
        spec = (
            service.build_identity_spec(
                name=character.name,
                role=character.description or "",
                personality=character.personality or "",
                project_id=project_id,
                existing_specs=existing_specs,
            )
            if request.update_character or not current_spec
            else current_spec
        )
        spec["identity_anchor"] = service.identity_anchor(spec)
        prompt_pack = service.prompt_pack(spec, request.target_languages)
        distinctiveness = service.distinctiveness_report(existing_specs + [spec])

        if request.update_character:
            import json
            character.visual_description = json.dumps(spec, ensure_ascii=False)
            character.appearance = spec["identity_anchor"][:500]
            db_session.commit()
            db_session.refresh(character)

        return CharacterIdentityPlanResponse(
            character_id=character_id,
            identity_spec=spec,
            prompt_pack=prompt_pack,
            distinctiveness=distinctiveness,
        )
    except HTTPException:
        raise
    except Exception as e:
        db_session.rollback()
        logger.error(f"生成角色身份方案失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"生成角色身份方案失败: {e}")


@router.post("/{character_id}/identity-score", response_model=CharacterIdentityScoreResponse)
def score_character_identity(
    project_id: int,
    character_id: int,
    request: CharacterIdentityScoreRequest,
    db_session: Session = Depends(get_db_session)
):
    """
    对生成结果的结构化五官标注进行评分。图片级评分后续接本地 VLM。
    """
    character = db_session.query(Character).filter(
        Character.id == character_id,
        Character.project_id == project_id
    ).first()
    if not character:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"角色不存在: {character_id}")
    expected = load_identity_spec(character.visual_description)
    if not expected:
        raise HTTPException(status_code=409, detail="请先生成角色身份方案")
    result = CharacterIdentityService().score_observed_spec(expected, request.observed_spec)
    return CharacterIdentityScoreResponse(character_id=character_id, **result)


@router.post("/{character_id}/identity-score-image", response_model=CharacterIdentityImageScoreResponse)
def score_character_identity_image(
    project_id: int,
    character_id: int,
    request: CharacterIdentityImageScoreRequest,
    db_session: Session = Depends(get_db_session),
):
    """Use the local VLM to quantify identity fidelity for a registered reference image."""
    character = db_session.query(Character).filter(
        Character.id == character_id,
        Character.project_id == project_id,
    ).first()
    if not character:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"角色不存在: {character_id}")
    expected = load_identity_spec(character.visual_description)
    if not expected:
        raise HTTPException(status_code=409, detail="请先生成角色身份方案")
    manager = get_character_manager()
    allowed = {Path(path).resolve() for path in manager.get_character_references(character_id, project_id)}
    candidate = Path(request.reference_path).resolve()
    if candidate not in allowed:
        raise HTTPException(status_code=422, detail="只能审核当前角色已登记的参考图")
    try:
        observation = GenerationReviewService().observe_character_identity(candidate, expected)
    except ReviewError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    result = CharacterIdentityService().score_observed_spec(expected, observation["observed_spec"])
    return CharacterIdentityImageScoreResponse(
        character_id=character_id,
        reference_path=str(candidate),
        image_sha256=file_hash(candidate),
        observed_spec=observation["observed_spec"],
        observation_evidence=observation["evidence"],
        **result,
    )


@router.post("/{character_id}/generate-reference", response_model=CharacterReferenceGenerateResponse)
def generate_reference_image(
    project_id: int,
    character_id: int,
    request: CharacterReferenceGenerateRequest,
    db_session: Session = Depends(get_db_session)
):
    """
    为项目角色自动生成多张定妆候选图，择优后保存为该角色参考图。
    """
    try:
        character = db_session.query(Character).filter(
            Character.id == character_id,
            Character.project_id == project_id
        ).first()
        if not character:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"角色不存在: {character_id}")
        identity_spec = load_identity_spec(character.visual_description)
        if not identity_spec:
            raise HTTPException(status_code=409, detail="请先生成角色身份方案，再生成定妆参考图")
        from src.utils.storage import storage_manager
        save_dir = storage_manager.base_path / "characters" / str(project_id) / str(character_id) / "reference_generated"
        result = CharacterReferenceAutoGenerator().generate_multiple_references(
            character_name=character.name,
            role=character.description or "short-drama character",
            personality=character.personality or "",
            count=request.count,
            identity_spec=identity_spec,
            save_dir=str(save_dir),
        )
        if not result.get("success") or not result.get("reference_image_path"):
            raise HTTPException(status_code=500, detail=result.get("message", "自动定妆失败"))
        character_manager = get_character_manager()
        saved = character_manager.save_character_reference(
            character_id=character_id,
            project_id=project_id,
            image_path=result["reference_image_path"],
            description="auto selected reference",
        )
        references = character_manager.get_character_references(character_id, project_id)
        return CharacterReferenceGenerateResponse(
            character_id=character_id,
            reference=CharacterReferenceResponse(
                id=len(references),
                character_id=character_id,
                image_path=saved,
                description="auto selected reference",
            ),
            candidate_images=result.get("reference_images", []),
            quality_report=result.get("quality_report", {}),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"自动生成角色参考图失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"自动生成角色参考图失败: {e}")


@router.post("/{character_id}/generate-turnaround-album", response_model=CharacterTurnaroundGenerateResponse)
def generate_turnaround_album(
    project_id: int,
    character_id: int,
    request: CharacterTurnaroundGenerateRequest,
    db_session: Session = Depends(get_db_session)
):
    """
    自动生成角色生产级立体画册候选，并可直接冻结为立体画册。
    """
    try:
        character = db_session.query(Character).filter(
            Character.id == character_id,
            Character.project_id == project_id
        ).first()
        if not character:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"角色不存在: {character_id}")
        identity_spec = load_identity_spec(character.visual_description)
        if not identity_spec:
            raise HTTPException(status_code=409, detail="请先生成角色身份方案，再生成立体画册")
        from src.utils.storage import storage_manager
        save_dir = (storage_manager.base_path / "characters" / str(project_id) / str(character_id)
                    / "turnaround_generated" / f"run-{uuid4().hex}")
        manager = get_character_manager()
        if request.freeze_album:
            pack = manager.validate_character_asset_pack(character_id, project_id, identity_spec,
                                                         personality=character.personality)
            manifest = pack.get("manifest") or {}
            references = manifest.get("reference_paths") or []
            if pack.get("status") != "valid" or not references:
                raise HTTPException(status_code=409, detail="请先审核并冻结当前角色主参考，再生成立体画册")
        else:
            references = manager.get_character_references(character_id, project_id)
        result = CharacterReferenceAutoGenerator().generate_turnaround_album(
            character_name=character.name,
            role=character.description or "short-drama character",
            personality=character.personality or "",
            count_per_view=request.count_per_view,
            save_dir=str(save_dir),
            identity_spec=identity_spec,
            identity_reference_image=references[0] if references else None,
            review_front=request.freeze_album,
        )
        if not result.get("success"):
            error_type = result.get("error_type")
            detail = result.get("message", "立体画册生成失败")
            if error_type == "quality_gate":
                raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=detail)
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=detail)
        album = None
        if request.freeze_album:
            unreviewed = [
                view for view, report in result.get("quality_reports", {}).items()
                if isinstance(report, dict) and report.get("status") == "not_reviewed"
            ]
            if unreviewed:
                raise HTTPException(
                    status_code=409,
                    detail="以下角色视角尚未单独审核，不能自动冻结：" + ", ".join(unreviewed),
                )
            try:
                album = CharacterTurnaroundAlbumService().freeze_album(
                    character=character,
                    view_paths=result["selected_views"],
                    notes="auto generated turnaround album",
                )
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc))
        return CharacterTurnaroundGenerateResponse(
            character_id=character_id,
            selected_views=result["selected_views"],
            candidate_images=result["candidate_images"],
            quality_reports=result["quality_reports"],
            album=album,
        )
    except HTTPException:
        raise
    except ReviewError as exc:
        logger.warning(f"角色立体画册质量门禁未通过: {exc}")
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except Exception as e:
        logger.error(f"自动生成角色立体画册失败: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="自动生成角色立体画册失败：内部错误，请查看服务日志",
        ) from e


@router.post("/{character_id}/freeze-asset-pack", response_model=CharacterAssetPackResponse)
def freeze_character_asset_pack(
    project_id: int,
    character_id: int,
    request: CharacterAssetFreezeRequest,
    db_session: Session = Depends(get_db_session)
):
    """
    冻结角色身份档案和参考图，作为后续短剧生成的定妆资产包。
    """
    try:
        character = db_session.query(Character).filter(
            Character.id == character_id,
            Character.project_id == project_id
        ).first()
        if not character:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"角色不存在: {character_id}")
        identity_spec = load_identity_spec(character.visual_description)
        if not identity_spec:
            raise HTTPException(status_code=409, detail="请先生成角色身份方案")
        all_specs = [
            spec for item in db_session.query(Character).filter(Character.project_id == project_id).all()
            for spec in [load_identity_spec(item.visual_description)]
            if spec
        ]
        distinctiveness = CharacterIdentityService().distinctiveness_report(all_specs)
        if distinctiveness.get("status") == "needs_revision":
            raise HTTPException(status_code=409, detail="角色身份差异度不足，不能冻结定妆包")
        character_manager = get_character_manager()
        try:
            asset_pack = character_manager.freeze_character_asset_pack(
                character_id=character_id,
                project_id=project_id,
                identity_spec=identity_spec,
                distinctiveness=distinctiveness,
                notes=request.notes or "",
                personality=character.personality or "",
                voice_profile={
                    key: getattr(request, field) or ""
                    for key, field in (("voice_id", "voice_id"), ("style", "voice_style"), ("language", "voice_language"))
                    if field in request.model_fields_set
                },
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return CharacterAssetPackResponse(
            character_id=character_id,
            status=asset_pack["status"],
            asset_pack=asset_pack,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"冻结角色定妆包失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"冻结角色定妆包失败: {e}")


@router.get("/{character_id}/asset-pack", response_model=CharacterAssetPackResponse)
def get_character_asset_pack(
    project_id: int,
    character_id: int,
    db_session: Session = Depends(get_db_session),
):
    """读取角色当前冻结的定妆/声音资产，供工作台恢复编辑状态。"""
    character = db_session.query(Character).filter(
        Character.id == character_id,
        Character.project_id == project_id,
    ).first()
    if not character:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"角色不存在: {character_id}")
    asset_pack = get_character_manager().get_character_asset_pack(character_id, project_id) or {}
    album_service = CharacterTurnaroundAlbumService()
    album = album_service.validate_album(character)
    historical = album.get("manifest") or {}
    historical_views = historical.get("views") if isinstance(historical.get("views"), dict) else {}
    root = album_service._album_path(project_id, character_id).parent.resolve()
    accessible = {}
    for view, item in historical_views.items():
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            continue
        try:
            path = album_service._owned_image(root, item["path"])
            accessible[view] = str(path)
        except (OSError, ValueError):
            continue
    return CharacterAssetPackResponse(
        character_id=character_id,
        status=str(asset_pack.get("status") or "missing"),
        asset_pack=asset_pack,
        turnaround={**{key: album.get(key) for key in (
            "status", "verified_views", "missing", "stale", "review_issues", "revision", "history"
        )}, "regenerate_views": album.get("regenerate_views", album.get("missing", [])), "views": accessible},
    )


@router.post("/{character_id}/freeze-turnaround-album", response_model=CharacterTurnaroundAlbumResponse)
def freeze_character_turnaround_album(
    project_id: int,
    character_id: int,
    request: CharacterTurnaroundAlbumFreezeRequest,
    db_session: Session = Depends(get_db_session)
):
    """
    冻结角色生产级立体画册，作为短剧生成的立体定妆依据。
    """
    try:
        character = db_session.query(Character).filter(
            Character.id == character_id,
            Character.project_id == project_id
        ).first()
        if not character:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"角色不存在: {character_id}")
        try:
            album = CharacterTurnaroundAlbumService().freeze_album(
                character=character,
                view_paths=request.views,
                notes=request.notes or "",
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return CharacterTurnaroundAlbumResponse(
            character_id=character_id,
            status=album["status"],
            album=album,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"冻结角色立体画册失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"冻结角色立体画册失败: {e}")


@router.post("/{character_id}/reference", response_model=CharacterReferenceResponse)
def upload_reference_image(
    project_id: int,
    character_id: int,
    file: UploadFile = File(...),
    description: Optional[str] = None,
    db_session: Session = Depends(get_db_session)
):
    """
    上传角色参考图像
    
    Args:
        project_id: 项目ID
        character_id: 角色ID
        file: 参考图像文件
        description: 图像描述
        db_session: 数据库会话
    
    Returns:
        参考图像信息
    """
    try:
        logger.info(f"上传角色参考图像: character_id={character_id}, file={file.filename}")
        
        # 检查角色是否存在
        character = db_session.query(Character).filter(
            Character.id == character_id,
            Character.project_id == project_id
        ).first()
        
        if not character:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"角色不存在: {character_id}"
            )
        
        # 保存上传的文件
        from src.services.character_service import get_character_manager
        character_manager = get_character_manager()
        
        # 创建临时目录保存上传文件
        temp_dir = Path("./storage/temp")
        temp_dir.mkdir(parents=True, exist_ok=True)
        from uuid import uuid4
        from io import BytesIO
        from PIL import Image
        content = file.file.read(10 * 1024 * 1024 + 1)
        if len(content) > 10 * 1024 * 1024:
            raise HTTPException(413, "参考图不能超过 10 MB")
        try:
            Image.open(BytesIO(content)).verify()
        except Exception:
            raise HTTPException(400, "参考图格式无效")
        temp_path = temp_dir / f"{uuid4().hex}.png"
        
        with open(temp_path, "wb") as buffer:
            buffer.write(content)
        
        # 保存到角色参考目录；无论成功与否都清理临时文件
        try:
            reference_path = character_manager.save_character_reference(
                character_id=character_id,
                project_id=project_id,
                image_path=str(temp_path),
                description=description or ""
            )
        finally:
            try:
                os.remove(temp_path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning(f"清理参考图临时文件失败: {temp_path}, {exc}")

        logger.info(f"参考图像保存成功: {reference_path}")
        
        return CharacterReferenceResponse(
            id=len(character_manager.get_character_references(character_id, project_id)),
            character_id=character_id,
            image_path=reference_path,
            description=description or ""
        )
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"上传参考图像失败: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="上传参考图像时发生错误"
        )


@router.get("/{character_id}/references", response_model=List[CharacterReferenceResponse])
def list_reference_images(
    project_id: int,
    character_id: int,
    db_session: Session = Depends(get_db_session)
):
    """
    获取角色的所有参考图像
    
    Args:
        project_id: 项目ID
        character_id: 角色ID
        db_session: 数据库会话
    
    Returns:
        参考图像列表
    """
    try:
        logger.info(f"获取角色参考图像: character_id={character_id}")
        
        # 检查角色是否存在
        character = db_session.query(Character).filter(
            Character.id == character_id,
            Character.project_id == project_id
        ).first()
        
        if not character:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"角色不存在: {character_id}"
            )
        
        # 获取参考图像
        from src.services.character_service import get_character_manager
        character_manager = get_character_manager()
        references = character_manager.get_character_references(character_id, project_id)
        
        return [
            CharacterReferenceResponse(
                id=i + 1,
                character_id=character_id,
                image_path=ref_path,
                description=""
            )
            for i, ref_path in enumerate(references)
        ]
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取参考图像失败: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="获取参考图像时发生错误"
        )


@router.delete("/{character_id}", response_model=MessageResponse)
def delete_character(
    project_id: int,
    character_id: int,
    db_session: Session = Depends(get_db_session)
):
    """
    删除角色
    
    Args:
        project_id: 项目ID
        character_id: 角色ID
        db_session: 数据库会话
    
    Returns:
        删除成功消息
    """
    try:
        logger.info(f"删除角色: character_id={character_id}")
        
        character = db_session.query(Character).filter(
            Character.id == character_id,
            Character.project_id == project_id
        ).first()
        
        if not character:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"角色不存在: {character_id}"
            )
        
        db_session.delete(character)
        db_session.commit()
        
        logger.info(f"角色删除成功: character_id={character_id}")
        
        return MessageResponse(message=f"角色 {character.name} 已删除")
    
    except HTTPException:
        raise
    except Exception as e:
        db_session.rollback()
        logger.error(f"删除角色失败: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="删除角色时发生错误"
        )
