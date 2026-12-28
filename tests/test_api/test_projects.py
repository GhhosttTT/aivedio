"""
项目管理 API 测试

测试项目相关的 API 端点
"""

import pytest
import json
from pathlib import Path
from fastapi import HTTPException
from fastapi.testclient import TestClient
from unittest.mock import Mock, patch
from datetime import datetime

from src.api.app import create_app
from src.api.dependencies import get_current_user, require_project_access
from src.database.session import get_db_session
from src.database.models import Project, Character, Scene, User, TaskStatus, ProjectStatus
from src.api.routes.projects import ProductionOptions, _draft_evidence_status, _normalized_production_options
from src.services.generation_review import file_hash


def _write_draft_evidence(scene, payload: dict) -> None:
    video_path = Path(scene.video_path)
    video_path.write_bytes(b"draft-video")
    Path(scene.video_path).with_suffix(".provider.json").write_text(
        json.dumps({
            "provider_name": "seedance_api",
            **payload,
            "video_sha256": file_hash(video_path),
        }),
        encoding="utf-8",
    )


@pytest.fixture
def client():
    """
    创建测试客户端
    
    Returns:
        TestClient 实例
    """
    app = create_app()
    user = User(id=1, username="testuser", email="test@example.com", hashed_password="x", is_active=True)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[require_project_access] = lambda: None
    return TestClient(app)


@pytest.fixture
def mock_project():
    """
    创建模拟项目对象
    
    Returns:
        Mock Project 对象
    """
    project = Mock(spec=Project)
    project.id = 1
    project.name = "测试项目"
    project.description = "这是一个测试项目"
    project.theme = "科幻"
    project.outline = "一个关于未来的故事"
    project.status = "draft"
    project.created_at = datetime.now()
    project.updated_at = datetime.now()
    project.script = None
    project.final_video_path = None
    project.characters = []
    project.scenes = []
    return project


def test_create_project_success(client):
    """
    测试创建项目成功
    """
    with patch("src.api.routes.projects.ProjectManager") as mock_pm_class, \
         patch("src.api.routes.projects.get_db_session") as mock_get_db:
        
        mock_pm = Mock()
        mock_pm_class.return_value = mock_pm
        mock_get_db.return_value = iter([Mock()])  # Mock 数据库会话
        
        # 模拟创建项目
        mock_project = Mock(spec=Project)
        mock_project.id = 1
        mock_project.name = "新项目"
        mock_project.description = "项目描述"
        mock_project.theme = None
        mock_project.outline = None
        mock_project.status = "draft"
        mock_project.created_at = datetime.now()
        mock_project.updated_at = datetime.now()
        mock_project.script = None
        mock_project.final_video_path = None
        mock_project.characters = []
        mock_project.scenes = []
        
        mock_pm.create_project.return_value = mock_project
        
        # 发送请求
        response = client.post(
            "/api/projects",
            json={
                "name": "新项目",
                "description": "项目描述"
            }
        )
        
        assert response.status_code == 201
        data = response.json()
        assert data["id"] == 1
        assert data["name"] == "新项目"
        assert data["status"] == "draft"


def test_create_project_invalid_name(client):
    """
    测试创建项目时名称包含非法字符
    """
    response = client.post(
        "/api/projects",
        json={
            "name": "项目/名称",  # 包含非法字符
            "description": "项目描述"
        }
    )
    
    assert response.status_code == 422  # Pydantic 验证错误


def test_create_project_empty_name(client):
    """
    测试创建项目时名称为空
    """
    response = client.post(
        "/api/projects",
        json={
            "name": "",
            "description": "项目描述"
        }
    )
    
    assert response.status_code == 422  # Pydantic 验证错误


def test_get_project_success(client, mock_project):
    """
    测试获取项目成功
    """
    with patch("src.api.routes.projects.ProjectManager") as mock_get_pm:
        mock_pm = Mock()
        mock_get_pm.return_value = mock_pm
        mock_pm.get_project.return_value = mock_project
        
        response = client.get("/api/projects/1")
        
        assert response.status_code == 200
        data = response.json()
        assert data["id"] == 1
        assert data["name"] == "测试项目"


def test_get_project_not_found(client):
    """
    测试获取不存在的项目
    """
    with patch("src.api.routes.projects.ProjectManager") as mock_get_pm:
        mock_pm = Mock()
        mock_get_pm.return_value = mock_pm
        mock_pm.get_project.return_value = None
        
        response = client.get("/api/projects/999")
        
        assert response.status_code == 404


def test_draft_evidence_status_requires_current_seedance_sidecars(tmp_path):
    scene = Mock(spec=Scene)
    scene.scene_number = 2
    scene.video_path = str(tmp_path / "scene-02.mp4")
    _write_draft_evidence(scene, {
        "provider_task_id": "draft-2",
        "requested_draft": True,
    })
    project = Mock()
    project.scenes = [scene]

    assert _draft_evidence_status(project) == {
        "draft_ready": True,
        "draft_missing_scenes": [],
        "draft_expired_scenes": [],
    }

    Path(scene.video_path).write_bytes(b"changed-video")
    assert _draft_evidence_status(project) == {
        "draft_ready": False,
        "draft_missing_scenes": [2],
        "draft_expired_scenes": [],
    }


def test_draft_evidence_status_reports_expired_seedance_sidecars(tmp_path):
    scene = Mock(spec=Scene)
    scene.scene_number = 3
    scene.video_path = str(tmp_path / "scene-03.mp4")
    _write_draft_evidence(scene, {
        "provider_task_id": "draft-3",
        "requested_draft": True,
        "provider_created_at": "2026-10-01T00:00:00Z",
    })
    project = Mock()
    project.scenes = [scene]

    status = _draft_evidence_status(project)
    assert status["draft_ready"] is False
    assert status["draft_missing_scenes"] == []
    assert status["draft_expired_scenes"] == [3]


def test_update_project_success(client, mock_project):
    """
    测试更新项目成功
    """
    with patch("src.api.routes.projects.ProjectManager") as mock_get_pm:
        mock_pm = Mock()
        mock_get_pm.return_value = mock_pm
        
        # 更新后的项目
        updated_project = Mock(spec=Project)
        updated_project.id = 1
        updated_project.name = "更新后的项目"
        updated_project.description = "更新后的描述"
        updated_project.theme = None
        updated_project.outline = None
        updated_project.status = "draft"
        updated_project.created_at = datetime.now()
        updated_project.updated_at = datetime.now()
        updated_project.script = None
        updated_project.final_video_path = None
        updated_project.characters = []
        updated_project.scenes = []
        
        mock_pm.update_project.return_value = updated_project
        
        response = client.put(
            "/api/projects/1",
            json={
                "name": "更新后的项目",
                "description": "更新后的描述"
            }
        )
        
        assert response.status_code == 200
        data = response.json()
        assert data["name"] == "更新后的项目"


def test_update_project_not_found(client):
    """
    测试更新不存在的项目
    """
    with patch("src.api.routes.projects.ProjectManager") as mock_get_pm:
        mock_pm = Mock()
        mock_get_pm.return_value = mock_pm
        mock_pm.update_project.return_value = None
        
        response = client.put(
            "/api/projects/999",
            json={"name": "新名称"}
        )
        
        assert response.status_code == 404


def test_delete_project_success(client):
    """
    测试删除项目成功
    """
    with patch("src.api.routes.projects.ProjectManager") as mock_get_pm:
        mock_pm = Mock()
        mock_get_pm.return_value = mock_pm
        mock_pm.delete_project.return_value = True
        
        response = client.delete("/api/projects/1")
        
        assert response.status_code == 200
        data = response.json()
        assert "删除成功" in data["message"]


def test_delete_project_not_found(client):
    """
    测试删除不存在的项目
    """
    with patch("src.api.routes.projects.ProjectManager") as mock_get_pm:
        mock_pm = Mock()
        mock_get_pm.return_value = mock_pm
        mock_pm.delete_project.return_value = False
        
        response = client.delete("/api/projects/999")
        
        assert response.status_code == 404


def test_list_projects_success(client, mock_project):
    """
    测试列出项目成功
    """
    with patch("src.api.routes.projects.ProjectManager") as mock_get_pm:
        mock_pm = Mock()
        mock_get_pm.return_value = mock_pm
        mock_pm.list_projects.return_value = [mock_project]
        mock_pm.count_projects.return_value = 1
        
        response = client.get("/api/projects?page=1&page_size=10")
        
        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 1
        assert data["page"] == 1
        assert data["page_size"] == 10
        assert len(data["projects"]) == 1


def test_list_projects_with_status_filter(client, mock_project):
    """
    测试按状态过滤项目列表
    """
    with patch("src.api.routes.projects.ProjectManager") as mock_get_pm:
        mock_pm = Mock()
        mock_get_pm.return_value = mock_pm
        mock_pm.list_projects.return_value = [mock_project]
        mock_pm.count_projects.return_value = 1
        
        response = client.get("/api/projects?status_filter=draft&page=1&page_size=10")
        
        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 1


def test_generate_script_success(client, mock_project):
    """
    测试生成剧本成功
    """
    with patch("src.api.routes.projects.ProjectManager") as mock_get_pm, \
         patch("src.api.routes.projects.ScriptGenerator") as mock_get_sg:
        
        mock_pm = Mock()
        mock_sg = Mock()
        mock_get_pm.return_value = mock_pm
        mock_get_sg.return_value = mock_sg
        
        # 模拟项目存在
        mock_pm.get_project.return_value = mock_project
        
        # 模拟生成剧本
        mock_sg.generate_script.return_value = None
        
        # 模拟更新后的项目（包含角色和分镜）
        updated_project = Mock(spec=Project)
        updated_project.id = 1
        updated_project.name = "测试项目"
        updated_project.description = "这是一个测试项目"
        updated_project.theme = "科幻"
        updated_project.outline = "一个关于未来的故事"
        updated_project.status = "script_generated"
        updated_project.created_at = datetime.now()
        updated_project.updated_at = datetime.now()
        updated_project.script = None
        updated_project.final_video_path = None
        
        # 正确设置角色和分镜的属性
        mock_character = Mock(spec=Character)
        mock_character.id = 1
        mock_character.name = "角色1"
        mock_character.description = "角色描述"
        mock_character.personality = ""
        mock_character.appearance = ""
        
        mock_scene = Mock(spec=Scene)
        mock_scene.id = 1
        mock_scene.scene_number = 1
        mock_scene.location = "地点"
        mock_scene.time_period = "时间"
        mock_scene.characters = "角色1"
        mock_scene.character_name = "角色1"
        mock_scene.dialogue = "对话"
        mock_scene.visual_description = "视觉描述"
        mock_scene.image_prompt = ""
        mock_scene.duration = 10.0
        mock_scene.image_path = None
        mock_scene.video_path = None
        mock_scene.audio_path = None
        mock_scene.subtitle_path = None
        
        updated_project.characters = [mock_character]
        updated_project.scenes = [mock_scene]
        
        mock_pm.get_project.side_effect = [mock_project, updated_project]
        
        response = client.post(
            "/api/projects/1/generate-script",
            json={
                "theme": "科幻",
                "outline": "一个关于未来的故事"
            }
        )
        
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "script_generated"


def test_generate_script_project_not_found(client):
    """
    测试生成剧本时项目不存在
    """
    with patch("src.api.routes.projects.ProjectManager") as mock_get_pm, \
         patch("src.api.routes.projects.ScriptGenerator") as mock_get_sg:
        
        mock_pm = Mock()
        mock_sg = Mock()
        mock_get_pm.return_value = mock_pm
        mock_get_sg.return_value = mock_sg
        mock_pm.get_project.return_value = None
        
        response = client.post(
            "/api/projects/999/generate-script",
            json={
                "theme": "科幻"
            }
        )
        
        assert response.status_code == 404


def test_generate_script_missing_theme_and_outline(client):
    """
    测试生成剧本时主题和大纲都为空
    """
    with patch("src.api.routes.projects.ProjectManager") as mock_get_pm, \
         patch("src.api.routes.projects.ScriptGenerator") as mock_get_sg:
        
        mock_pm = Mock()
        mock_sg = Mock()
        mock_get_pm.return_value = mock_pm
        mock_get_sg.return_value = mock_sg
        
        # 模拟项目存在但没有主题和大纲
        mock_project = Mock(spec=Project)
        mock_project.theme = None
        mock_project.outline = None
        mock_pm.get_project.return_value = mock_project
        
        # 模拟生成剧本时抛出 ValueError
        mock_sg.generate_script.side_effect = ValueError("主题和大纲至少需要提供一个")
        
        response = client.post(
            "/api/projects/1/generate-script",
            json={}
        )
        
        assert response.status_code == 400  # 输入验证错误


def test_regenerate_scene_success(client, mock_project):
    """
    测试重新生成分镜成功
    """
    with patch("src.api.routes.projects.ProjectManager") as mock_get_pm, \
         patch("src.api.routes.projects.ScriptGenerator") as mock_get_sg:
        
        mock_pm = Mock()
        mock_sg = Mock()
        mock_get_pm.return_value = mock_pm
        mock_get_sg.return_value = mock_sg
        
        mock_pm.get_project.return_value = mock_project
        mock_sg.regenerate_scene.return_value = None
        
        response = client.post(
            "/api/projects/1/regenerate-scene",
            json={"scene_number": 1}
        )
        
        assert response.status_code == 200


def test_produce_video_success(client, mock_project):
    """
    测试提交生产任务成功
    """
    with patch("src.api.routes.projects.ProjectManager") as mock_get_pm, \
         patch("src.api.routes.projects.TaskOrchestrator") as mock_get_to:
        
        mock_pm = Mock()
        mock_to = Mock()
        mock_get_pm.return_value = mock_pm
        mock_get_to.return_value = mock_to
        
        # 模拟项目有分镜
        mock_project.scenes = [Mock(spec=Scene)]
        mock_pm.get_project.return_value = mock_project
        
        # 模拟创建任务
        mock_task = Mock()
        mock_task.id = 1
        mock_task.task_id = "task-123"
        mock_task.celery_task_id = "task-123"
        mock_task.project_id = 1
        mock_task.status = TaskStatus.PENDING
        mock_task.progress = 0.0
        mock_task.current_step = "初始化"
        mock_task.total_steps = 10
        mock_task.created_at = datetime.now()
        mock_task.updated_at = datetime.now()
        mock_task.error_message = None
        
        fake_db = Mock()
        fake_db.query.return_value.filter.return_value.first.return_value = mock_task
        client.app.dependency_overrides[get_db_session] = lambda: fake_db
        mock_to.create_production_task.return_value = "task-123"
        
        response = client.post("/api/projects/1/produce")
        
        assert response.status_code == 200
        data = response.json()
        assert data["task_id"] == "task-123"
        assert data["status"] == "pending"


def test_produce_video_no_scenes(client, mock_project):
    """
    测试提交生产任务时项目没有分镜
    """
    with patch("src.api.routes.projects.ProjectManager") as mock_get_pm:
        mock_pm = Mock()
        mock_get_pm.return_value = mock_pm
        
        # 模拟项目没有分镜
        mock_project.scenes = []
        mock_pm.get_project.return_value = mock_project
        
        response = client.post("/api/projects/1/produce")
        
        assert response.status_code == 400


def test_promote_drafts_reuses_requested_model(client, tmp_path):
    project = Mock(spec=Project)
    project.id = 1
    scene = Mock(spec=Scene)
    scene.id = 11
    scene.scene_number = 1
    scene.video_path = str(tmp_path / "scene-01.mp4")
    project.scenes = [scene]
    _write_draft_evidence(scene, {
        "provider_task_id": "draft-task-1",
        "requested_draft": True,
        "requested_model": "doubao-seedance-2-5-260628",
        "requested_output_format": "mov",
        "requested_watermark": False,
        "requested_return_last_frame": True,
    })

    task_record = Mock()
    task_record.celery_task_id = "promote-task"
    task_record.project_id = 1
    task_record.status = TaskStatus.PENDING
    task_record.progress = 0.0
    task_record.current_step = "初始化"
    task_record.total_steps = 1
    task_record.created_at = datetime.now()
    task_record.updated_at = datetime.now()
    task_record.error_message = None
    db = Mock()
    db.query.return_value.filter.return_value.first.side_effect = [project, task_record]

    with patch("src.api.routes.projects.TaskOrchestrator") as mock_orchestrator:
        mock_orchestrator.return_value.create_production_task.return_value = "promote-task"
        client.app.dependency_overrides[get_db_session] = lambda: db
        response = client.post("/api/projects/1/promote-drafts")

    assert response.status_code == 200
    kwargs = mock_orchestrator.return_value.create_production_task.call_args.kwargs
    assert kwargs["model"] == "doubao-seedance-2-5-260628"
    assert kwargs["output_format"] == "mov"
    assert kwargs["watermark"] is False
    assert kwargs["return_last_frame"] is True


def test_promote_drafts_rejects_stale_provider_evidence(client, tmp_path):
    project = Mock(spec=Project)
    project.id = 1
    project.status = ProjectStatus.SCRIPT_GENERATED
    project.final_video_path = None
    scene = Mock(spec=Scene)
    scene.id = 11
    scene.scene_number = 1
    scene.video_path = str(tmp_path / "scene-01.mp4")
    Path(scene.video_path).write_bytes(b"new-video")
    Path(scene.video_path).with_suffix(".provider.json").write_text(json.dumps({
        "provider_task_id": "old-draft",
        "requested_draft": True,
        "video_sha256": "stale-hash",
    }), encoding="utf-8")
    project.scenes = [scene]
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = project

    with patch("src.api.routes.projects.TaskOrchestrator") as mock_orchestrator:
        client.app.dependency_overrides[get_db_session] = lambda: db
        response = client.post("/api/projects/1/promote-drafts")

    assert response.status_code == 400
    assert "没有可提升的 Draft" in response.json()["detail"]
    mock_orchestrator.assert_not_called()


def test_promote_drafts_rejects_non_seedance_provider_evidence(client, tmp_path):
    project = Mock(spec=Project)
    project.id = 1
    project.status = ProjectStatus.SCRIPT_GENERATED
    project.final_video_path = None
    scene = Mock(spec=Scene)
    scene.id = 11
    scene.scene_number = 1
    scene.video_path = str(tmp_path / "scene-01.mp4")
    _write_draft_evidence(scene, {
        "provider_name": "jimeng_api",
        "provider_task_id": "other-provider-task",
        "requested_draft": True,
    })
    project.scenes = [scene]
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = project

    with patch("src.api.routes.projects.TaskOrchestrator") as mock_orchestrator:
        client.app.dependency_overrides[get_db_session] = lambda: db
        response = client.post("/api/projects/1/promote-drafts")

    assert response.status_code == 400
    assert "没有可提升的 Draft" in response.json()["detail"]
    mock_orchestrator.assert_not_called()


@pytest.mark.parametrize(
    ("project_status", "final_video_path", "message"),
    [
        (ProjectStatus.IN_PRODUCTION, None, "正在制作"),
        (ProjectStatus.COMPLETED, "/storage/final.mp4", "已完成"),
    ],
)
def test_promote_drafts_is_idempotent_for_active_or_completed_project(
    client, project_status, final_video_path, message
):
    project = Mock(spec=Project)
    project.id = 1
    project.status = project_status
    project.final_video_path = final_video_path
    project.scenes = [Mock(spec=Scene)]
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = project

    with patch("src.api.routes.projects.TaskOrchestrator") as mock_orchestrator:
        client.app.dependency_overrides[get_db_session] = lambda: db
        response = client.post("/api/projects/1/promote-drafts")

    assert response.status_code == 409
    assert message in response.json()["detail"]
    mock_orchestrator.assert_not_called()


def test_promote_drafts_rejects_expired_draft(client, tmp_path):
    project = Mock(spec=Project)
    project.id = 1
    project.status = ProjectStatus.SCRIPT_GENERATED
    project.final_video_path = None
    scene = Mock(spec=Scene)
    scene.id = 1
    scene.scene_number = 1
    scene.video_path = str(tmp_path / "scene-01.mp4")
    _write_draft_evidence(scene, {
        "provider_task_id": "expired-draft",
        "requested_draft": True,
        "requested_model": "doubao-seedance-2-5-260628",
        "provider_created_at": "2026-10-01T00:00:00Z",
    })
    project.scenes = [scene]
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = project

    with patch("src.api.routes.projects.TaskOrchestrator") as mock_orchestrator:
        client.app.dependency_overrides[get_db_session] = lambda: db
        response = client.post("/api/projects/1/promote-drafts")

    assert response.status_code == 410
    assert "超过 7 天" in response.json()["detail"]
    mock_orchestrator.assert_not_called()


def test_promote_drafts_rejects_provider_declared_expiry(client, tmp_path):
    project = Mock(spec=Project)
    project.id = 1
    project.status = ProjectStatus.SCRIPT_GENERATED
    project.final_video_path = None
    scene = Mock(spec=Scene)
    scene.id = 1
    scene.scene_number = 1
    scene.video_path = str(tmp_path / "scene-01.mp4")
    _write_draft_evidence(scene, {
        "provider_task_id": "declared-expired-draft",
        "requested_draft": True,
        "requested_model": "doubao-seedance-2-5-260628",
        "provider_created_at": "2026-10-17T00:00:00Z",
        "provider_expires_at": "2026-10-17T12:00:00Z",
    })
    project.scenes = [scene]
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = project

    with patch("src.api.routes.projects.TaskOrchestrator") as mock_orchestrator:
        client.app.dependency_overrides[get_db_session] = lambda: db
        response = client.post("/api/projects/1/promote-drafts")

    assert response.status_code == 410
    mock_orchestrator.assert_not_called()


def test_promote_drafts_rejects_mixed_output_controls(client, tmp_path):
    project = Mock(spec=Project)
    project.id = 1
    project.scenes = []
    controls = (("mp4", False, True), ("mov", False, True))
    for index, (output_format, watermark, return_last_frame) in enumerate(controls, start=1):
        scene = Mock(spec=Scene)
        scene.id = index
        scene.scene_number = index
        scene.video_path = str(tmp_path / f"scene-{index:02d}.mp4")
        _write_draft_evidence(scene, {
            "provider_task_id": f"draft-task-{index}",
            "requested_draft": True,
            "requested_model": "doubao-seedance-2-5-260628",
            "requested_output_format": output_format,
            "requested_watermark": watermark,
            "requested_return_last_frame": return_last_frame,
        })
        project.scenes.append(scene)
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = project

    with patch("src.api.routes.projects.TaskOrchestrator") as mock_orchestrator:
        client.app.dependency_overrides[get_db_session] = lambda: db
        response = client.post("/api/projects/1/promote-drafts")

    assert response.status_code == 400
    assert "多个输出格式" in response.json()["detail"]
    mock_orchestrator.assert_not_called()


def test_promote_drafts_rejects_mixed_models(client, tmp_path):
    project = Mock(spec=Project)
    project.id = 1
    project.scenes = []
    for index, model in enumerate(("doubao-seedance-2-5-260628", "doubao-seedance-2-0-260128"), start=1):
        scene = Mock(spec=Scene)
        scene.id = index
        scene.scene_number = index
        scene.video_path = str(tmp_path / f"scene-{index:02d}.mp4")
        _write_draft_evidence(scene, {
            "provider_task_id": f"draft-task-{index}",
            "requested_draft": True,
            "requested_model": model,
        })
        project.scenes.append(scene)
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = project

    with patch("src.api.routes.projects.TaskOrchestrator") as mock_orchestrator:
        client.app.dependency_overrides[get_db_session] = lambda: db
        response = client.post("/api/projects/1/promote-drafts")

    assert response.status_code == 400
    assert "多个 Seedance 模型" in response.json()["detail"]
    mock_orchestrator.assert_not_called()


def test_normalized_production_options_accepts_and_normalizes_controls():
    from inspect import signature
    from src.services.task_orchestrator import TaskOrchestrator

    normalized = _normalized_production_options(ProductionOptions(
        resolution=" 1080P ", output_format=" MOV ", duration_seconds=15,
        return_last_frame=False, camera_fixed=True, watermark=True,
    ))

    signature(TaskOrchestrator.create_production_task).bind(None, 1, **normalized)
    assert normalized == {
        "resolution": "1080p",
        "output_format": "mov",
        "duration_seconds": 15,
        "return_last_frame": False,
        "camera_fixed": True,
        "watermark": True,
        "sequence_level_multi_shot": None,
    }


def test_normalized_production_options_rejects_unsupported_preview_mode():
    with pytest.raises(HTTPException) as error:
        _normalized_production_options(ProductionOptions(video_render_mode="preview"))
    assert error.value.status_code == 422


@pytest.mark.parametrize("overrides", [{"provider": "local_omni"}, {"video_render_mode": "preview"}])
def test_repair_scene_rejects_unsupported_overrides(overrides):
    from src.api.routes.projects import repair_scene_generation
    from src.api.schemas import RepairSceneRequest

    with pytest.raises(HTTPException) as error:
        repair_scene_generation(1, RepairSceneRequest(scene_number=1, action="regenerate_video", **overrides), Mock())
    assert error.value.status_code == 422


def test_normalized_production_options_rejects_4k_for_native_seedance_25(monkeypatch):
    monkeypatch.setattr("src.api.routes.projects.settings.GENERATION_PROVIDER", "seedance_api")
    monkeypatch.setattr("src.api.routes.projects.settings.SEEDANCE_MODEL", "doubao-seedance-2-5-260628")
    monkeypatch.setattr("src.api.routes.projects.settings.SEEDANCE_ENDPOINT", "https://ark.cn-beijing.volces.com/api/v3/contents/generations/tasks")
    monkeypatch.delenv("SEEDANCE_MODEL", raising=False)

    with pytest.raises(Exception) as error:
        _normalized_production_options(ProductionOptions(provider="seedance_api", resolution="4k"))

    assert error.value.status_code == 422
    assert "up to 1080p" in str(error.value.detail)


def test_normalized_production_options_uses_per_run_model_capability(monkeypatch):
    monkeypatch.setattr("src.api.routes.projects.settings.GENERATION_PROVIDER", "seedance_api")
    monkeypatch.setattr("src.api.routes.projects.settings.SEEDANCE_MODEL", "doubao-seedance-2-0-260128")
    monkeypatch.setattr("src.api.routes.projects.settings.SEEDANCE_ENDPOINT", "https://ark.cn-beijing.volces.com/api/v3/contents/generations/tasks")
    monkeypatch.setenv("SEEDANCE_API_FORMAT", "ark_v3")
    monkeypatch.delenv("SEEDANCE_MODEL", raising=False)

    with pytest.raises(Exception) as error:
        _normalized_production_options(ProductionOptions(
            provider="seedance_api",
            model="doubao-seedance-2-5-260628",
            resolution="4k",
        ))

    assert error.value.status_code == 422
    assert "up to 1080p" in str(error.value.detail)


def test_normalized_production_options_allows_4k_for_legacy_seedance_gateway(monkeypatch):
    monkeypatch.setattr("src.api.routes.projects.settings.GENERATION_PROVIDER", "seedance_api")
    monkeypatch.setattr("src.api.routes.projects.settings.SEEDANCE_MODEL", "doubao-seedance-2-5-260628")
    monkeypatch.setattr("src.api.routes.projects.settings.SEEDANCE_ENDPOINT", "https://gateway.example/v1/video")
    monkeypatch.setenv("SEEDANCE_API_FORMAT", "legacy")

    normalized = _normalized_production_options(ProductionOptions(
        provider="seedance_api", resolution="4k",
    ))

    assert normalized["resolution"] == "4k"


def test_normalized_production_options_rejects_mov_for_native_non_25_seedance(monkeypatch):
    monkeypatch.setattr("src.api.routes.projects.settings.GENERATION_PROVIDER", "seedance_api")
    monkeypatch.setattr("src.api.routes.projects.settings.SEEDANCE_MODEL", "doubao-seedance-2-0-260128")
    monkeypatch.setattr("src.api.routes.projects.settings.SEEDANCE_ENDPOINT", "https://ark.cn-beijing.volces.com/api/v3/contents/generations/tasks")
    monkeypatch.setenv("SEEDANCE_API_FORMAT", "ark_v3")
    monkeypatch.delenv("SEEDANCE_MODEL", raising=False)

    with pytest.raises(Exception) as error:
        _normalized_production_options(ProductionOptions(provider="seedance_api", output_format="mov"))

    assert error.value.status_code == 422
    assert "requires Seedance 2.5" in str(error.value.detail)


def test_normalized_production_options_rejects_draft_for_native_non_25_per_run_model(monkeypatch):
    monkeypatch.setattr("src.api.routes.projects.settings.GENERATION_PROVIDER", "seedance_api")
    monkeypatch.setattr("src.api.routes.projects.settings.SEEDANCE_MODEL", "doubao-seedance-2-5-260628")
    monkeypatch.setattr("src.api.routes.projects.settings.SEEDANCE_ENDPOINT", "https://ark.cn-beijing.volces.com/api/v3/contents/generations/tasks")
    monkeypatch.setenv("SEEDANCE_API_FORMAT", "ark_v3")
    monkeypatch.delenv("SEEDANCE_MODEL", raising=False)

    with pytest.raises(Exception) as error:
        _normalized_production_options(ProductionOptions(
            provider="seedance_api",
            model="doubao-seedance-2-0-260128",
            draft=True,
        ))

    assert error.value.status_code == 422
    assert "Draft" in str(error.value.detail)


def test_normalized_production_options_requires_draft_for_native_25_first_last_frame(monkeypatch):
    monkeypatch.setattr("src.api.routes.projects.settings.GENERATION_PROVIDER", "seedance_api")
    monkeypatch.setattr("src.api.routes.projects.settings.SEEDANCE_MODEL", "doubao-seedance-2-5-260628")
    monkeypatch.setattr("src.api.routes.projects.settings.SEEDANCE_ENDPOINT", "https://ark.cn-beijing.volces.com/api/v3/contents/generations/tasks")
    monkeypatch.setenv("SEEDANCE_API_FORMAT", "ark_v3")
    monkeypatch.delenv("SEEDANCE_MODEL", raising=False)

    with pytest.raises(Exception) as error:
        _normalized_production_options(ProductionOptions(
            provider="seedance_api", request_mode="first_last_frame", draft=False,
        ))

    assert error.value.status_code == 422
    assert "first_frame/first_last_frame" in str(error.value.detail)


def test_normalized_production_options_rejects_first_last_frame_on_seedance_10_fast(monkeypatch):
    monkeypatch.setattr("src.api.routes.projects.settings.GENERATION_PROVIDER", "seedance_api")
    monkeypatch.setattr("src.api.routes.projects.settings.SEEDANCE_MODEL", "doubao-seedance-1-0-pro-fast-251015")
    monkeypatch.setattr("src.api.routes.projects.settings.SEEDANCE_ENDPOINT", "https://ark.cn-beijing.volces.com/api/v3/contents/generations/tasks")
    monkeypatch.setenv("SEEDANCE_API_FORMAT", "ark_v3")
    monkeypatch.delenv("SEEDANCE_MODEL", raising=False)

    with pytest.raises(Exception) as error:
        _normalized_production_options(ProductionOptions(
            provider="seedance_api", request_mode="first_last_frame",
        ))

    assert error.value.status_code == 422
    assert "first_last_frame" in str(error.value.detail)


@pytest.mark.parametrize("payload", [
    {"resolution": "1440p"},
    {"output_format": "avi"},
    {"duration_seconds": 0},
    {"duration_seconds": 31},
    {"request_mode": "unknown"},
])
def test_normalized_production_options_rejects_invalid_controls(payload):
    with pytest.raises(Exception) as error:
        _normalized_production_options(ProductionOptions(**payload))
    assert error.value.status_code == 422


@pytest.mark.parametrize("payload", [
    {"multi_shot": True, "request_mode": "edit"},
    {"multi_shot": True, "request_mode": "extend"},
    {"draft": True, "draft_task_id": "draft-123"},
])
def test_normalized_production_options_rejects_conflicting_controls(payload):
    with pytest.raises(Exception) as error:
        _normalized_production_options(ProductionOptions(**payload))
    assert error.value.status_code == 422
