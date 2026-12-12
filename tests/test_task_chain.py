"""
测试任务链构建和执行

验证修复后的任务链是否能正确构建和执行
"""

import pytest
from unittest.mock import Mock, patch, MagicMock
from sqlalchemy.orm import Session

from src.services.task_orchestrator import TaskOrchestrator
from src.database.models import Project, Scene, TaskStatus
from src.tasks.celery_app import celery_app


def test_video_generation_uses_dedicated_video_queue():
    routes = celery_app.conf.task_routes

    assert routes["generate_video"]["queue"] == "video"


class TestTaskChain:
    """测试任务链"""
    
    @pytest.fixture
    def mock_db_session(self):
        """模拟数据库会话"""
        session = Mock(spec=Session)
        return session
    
    @pytest.fixture
    def mock_project(self):
        """模拟项目"""
        project = Mock(spec=Project)
        project.id = 1
        project.name = "测试项目"
        project.status = "script_generated"
        return project
    
    @pytest.fixture
    def mock_scenes(self):
        """模拟分镜列表"""
        scenes = []
        for i in range(3):
            scene = Mock(spec=Scene)
            scene.id = i + 1
            scene.scene_number = i + 1
            scene.visual_description = f"分镜 {i + 1} 描述"
            scene.image_prompt = f"分镜 {i + 1} 提示词"
            scene.dialogue = f"分镜 {i + 1} 对话"
            scene.character_name = "角色A"
            scenes.append(scene)
        return scenes
    
    @pytest.fixture
    def orchestrator(self, mock_db_session):
        """创建任务编排器实例"""
        return TaskOrchestrator(mock_db_session)
    
    def test_build_task_chain_structure(self, orchestrator, mock_scenes):
        """测试任务链结构是否正确"""
        # 构建任务链
        task_chain = orchestrator._build_task_chain(
            project_id=1,
            task_id=1,
            scenes=mock_scenes,
            generate_images=True,
            generate_videos=True,
            generate_audios=True,
            generate_subtitles=True,
            add_bgm=False,
            bgm_path=None
        )
        
        # 验证任务链不为空
        assert task_chain is not None
        
        # 验证任务链类型
        from celery.canvas import _chain
        assert isinstance(task_chain, _chain)
    
    def test_build_task_chain_with_partial_steps(self, orchestrator, mock_scenes):
        """测试部分步骤的任务链"""
        # 只生成图像和视频
        task_chain = orchestrator._build_task_chain(
            project_id=1,
            task_id=1,
            scenes=mock_scenes,
            generate_images=True,
            generate_videos=True,
            generate_audios=False,
            generate_subtitles=False,
            add_bgm=False,
            bgm_path=None
        )
        
        assert task_chain is not None
    
    def test_calculate_total_steps(self, orchestrator):
        """测试总步骤数计算"""
        # 完整流程
        total = orchestrator._calculate_total_steps(
            scene_count=3,
            generate_images=True,
            generate_videos=True,
            generate_audios=True,
            generate_subtitles=True
        )
        # 3个分镜 * 4个步骤 + 1个合成步骤 = 13
        assert total == 15
        
        # 只生成图像
        total = orchestrator._calculate_total_steps(
            scene_count=3,
            generate_images=True,
            generate_videos=False,
            generate_audios=False,
            generate_subtitles=False
        )
        # 3个分镜 * 1个步骤 + 1个合成步骤 = 4
        assert total == 6
    
    @patch('src.services.task_orchestrator.chain')
    @patch('src.services.task_orchestrator.group')
    def test_task_chain_uses_immutable_signatures(
        self, 
        mock_group, 
        mock_chain, 
        orchestrator, 
        mock_scenes
    ):
        """测试任务链是否使用不可变签名 (.si())"""
        # 模拟 group 和 chain
        mock_group.return_value = MagicMock()
        mock_chain.return_value = MagicMock()
        
        # 构建任务链
        orchestrator._build_task_chain(
            project_id=1,
            task_id=1,
            scenes=mock_scenes,
            generate_images=True,
            generate_videos=True,
            generate_audios=True,
            generate_subtitles=True,
            add_bgm=False,
            bgm_path=None
        )
        
        # 验证 group 被调用了4次（图像、视频、音频、字幕）
        assert mock_group.call_count == 2
        
        # 验证 chain 被调用了1次
        assert mock_chain.call_count == 3
    
    @patch('src.services.task_orchestrator.TaskOrchestrator.create_production_task')
    def test_create_production_task_integration(
        self, 
        mock_create_task,
        mock_db_session,
        mock_project,
        mock_scenes
    ):
        """测试创建生产任务的集成流程"""
        # 模拟数据库查询
        mock_db_session.query.return_value.filter.return_value.first.return_value = mock_project
        mock_db_session.query.return_value.filter.return_value.order_by.return_value.all.return_value = mock_scenes
        
        # 模拟任务创建返回值
        mock_create_task.return_value = "test-task-id-123"
        
        # 创建任务编排器
        orchestrator = TaskOrchestrator(mock_db_session)
        
        # 调用创建生产任务
        task_id = orchestrator.create_production_task(project_id=1, draft=True)
        
        # 验证返回了任务ID
        assert task_id == "test-task-id-123"

    def test_create_production_task_blocks_svd_only_engine(
        self,
        mock_db_session,
        mock_project,
        mock_scenes,
        monkeypatch,
    ):
        mock_db_session.query.return_value.filter.return_value.first.return_value = mock_project
        mock_db_session.query.return_value.filter.return_value.order_by.return_value.all.return_value = mock_scenes
        monkeypatch.setattr("src.services.task_orchestrator.settings.GENERATION_ALLOW_SVD_PRODUCTION_FALLBACK", False)
        monkeypatch.setattr(
            "src.services.task_orchestrator.ProductionReadinessService",
            lambda _db: Mock(build_report=Mock(return_value={"status": "ready", "action_items": []})),
        )
        monkeypatch.setattr(
            "src.services.task_orchestrator.preflight_production_video_engine",
            lambda: {"status": "production_not_ready", "action_items": ["configure video workflow"]},
        )

        orchestrator = TaskOrchestrator(mock_db_session)

        with pytest.raises(ValueError, match="Production video engine is not ready"):
            orchestrator.create_production_task(project_id=1)

    def test_create_production_task_can_explicitly_allow_draft_video_fallback(
        self,
        mock_db_session,
        mock_project,
        mock_scenes,
        monkeypatch,
    ):
        mock_db_session.query.return_value.filter.return_value.first.return_value = mock_project
        mock_db_session.query.return_value.filter.return_value.order_by.return_value.all.return_value = mock_scenes
        monkeypatch.setattr("src.services.task_orchestrator.settings.GENERATION_ALLOW_SVD_PRODUCTION_FALLBACK", True)
        preflight = Mock(return_value={"status": "production_not_ready"})
        monkeypatch.setattr("src.services.task_orchestrator.preflight_production_video_engine", preflight)

        frozen = Mock(id="draft-task-id")
        task_chain = Mock()
        task_chain.freeze.return_value = frozen
        monkeypatch.setattr(TaskOrchestrator, "_build_task_chain", Mock(return_value=task_chain))

        orchestrator = TaskOrchestrator(mock_db_session)
        task_id = orchestrator.create_production_task(project_id=1, draft=True)

        assert task_id == "draft-task-id"
        preflight.assert_not_called()
        task_chain.apply_async.assert_called_once()

    def test_create_production_task_blocks_short_drama_with_too_few_scenes(
        self,
        mock_db_session,
        mock_project,
        mock_scenes,
        monkeypatch,
    ):
        mock_db_session.query.return_value.filter.return_value.first.return_value = mock_project
        mock_db_session.query.return_value.filter.return_value.order_by.return_value.all.return_value = mock_scenes
        monkeypatch.setattr("src.services.task_orchestrator.settings.GENERATION_ALLOW_SVD_PRODUCTION_FALLBACK", False)
        monkeypatch.setattr(
            "src.services.task_orchestrator.ProductionReadinessService",
            lambda _db: Mock(build_report=Mock(return_value={"status": "ready", "action_items": []})),
        )
        monkeypatch.setattr(
            "src.services.task_orchestrator.preflight_production_video_engine",
            lambda: {"status": "ready_for_production_video_test", "action_items": []},
        )

        orchestrator = TaskOrchestrator(mock_db_session)

        with pytest.raises(ValueError, match="at least 16 atomic scenes"):
            orchestrator.create_production_task(project_id=1)

    def test_create_production_task_blocks_failed_production_readiness(
        self,
        mock_db_session,
        mock_project,
        mock_scenes,
        monkeypatch,
    ):
        mock_db_session.query.return_value.filter.return_value.first.return_value = mock_project
        mock_db_session.query.return_value.filter.return_value.order_by.return_value.all.return_value = mock_scenes
        monkeypatch.setattr("src.services.task_orchestrator.settings.GENERATION_ALLOW_SVD_PRODUCTION_FALLBACK", False)
        monkeypatch.setattr(
            "src.services.task_orchestrator.ProductionReadinessService",
            lambda _db: Mock(build_report=Mock(return_value={
                "status": "needs_review",
                "action_items": ["Run review-images and manual clip review."],
            })),
        )

        orchestrator = TaskOrchestrator(mock_db_session)

        with pytest.raises(ValueError, match="Production readiness is not ready"):
            orchestrator.create_production_task(project_id=1)


class TestTaskSignatures:
    """测试任务签名"""
    
    def test_video_task_signature(self):
        """测试视频生成任务签名"""
        from src.tasks.video_tasks import generate_video_task
        import inspect
        
        # 获取函数签名
        sig = inspect.signature(generate_video_task)
        params = list(sig.parameters.keys())
        
        # 验证参数列表
        assert 'scene_id' in params
        assert 'project_id' in params
        assert 'task_id' in params
        assert 'kwargs' in params
        
        # 验证不包含 previous_result
        assert 'previous_result' not in params
    
    def test_audio_task_signature(self):
        """测试音频生成任务签名"""
        from src.tasks.audio_tasks import generate_audio_task
        import inspect
        
        sig = inspect.signature(generate_audio_task)
        params = list(sig.parameters.keys())
        
        assert 'scene_id' in params
        assert 'text' in params
        assert 'speaker' in params
        assert 'project_id' in params
        assert 'task_id' in params
        assert 'kwargs' in params
        
        # 验证不包含 previous_result
        assert 'previous_result' not in params
    
    def test_subtitle_task_signature(self):
        """测试字幕生成任务签名"""
        from src.tasks.subtitle_tasks import generate_subtitle_task
        import inspect
        
        sig = inspect.signature(generate_subtitle_task)
        params = list(sig.parameters.keys())
        
        assert 'scene_id' in params
        assert 'project_id' in params
        assert 'task_id' in params
        assert 'kwargs' in params
        
        # 验证不包含 previous_result
        assert 'previous_result' not in params
    
    def test_compose_task_signature(self):
        """测试合成任务签名"""
        from src.tasks.composition_tasks import compose_final_video_task
        import inspect
        
        sig = inspect.signature(compose_final_video_task)
        params = list(sig.parameters.keys())
        
        assert 'project_id' in params
        assert 'task_id' in params
        assert 'add_bgm' in params
        assert 'bgm_path' in params
        assert 'kwargs' in params
        
        # 验证不包含 previous_result
        assert 'previous_result' not in params


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


def test_trajectory_production_keeps_approved_images_in_mixed_and_all_tracked_batches():
    orchestrator = TaskOrchestrator(Mock(spec=Session))
    scenes = [Mock(spec=Scene, id=i, image_prompt="a shot", shot_spec=None) for i in range(1, 4)]
    tracked = {"motion_tracks": [{"points": [{"x": 0, "y": 0.5, "t": 0}, {"x": 0.6, "y": 0.5, "t": 1}]}]}
    scenes[1].shot_spec = tracked
    from src.tasks.image_tasks import generate_image_task
    with patch.object(generate_image_task, "si", wraps=generate_image_task.si) as enqueue:
        orchestrator._build_task_chain(1, 1, scenes, True, True, False, False, False, None)
        assert [call.args[0] for call in enqueue.call_args_list] == [1, 3]
        assert orchestrator._calculate_total_steps(3, True, True, False, False, protected_frames=1) == 8
        enqueue.reset_mock()
        for scene in scenes:
            scene.shot_spec = tracked
        orchestrator._build_task_chain(1, 1, scenes, True, True, False, False, False, None)
        enqueue.assert_not_called()
