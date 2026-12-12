"""
SVD 服务单元测试

测试 SVDService 的核心功能
"""

import pytest
from unittest.mock import Mock, patch, MagicMock
from pathlib import Path

from src.services.svd_service import (
    SVDService,
    SVDError,
    _fit_image_to_svd_canvas,
    get_svd_service,
    cleanup_svd_service
)

import src.services.svd_service as svd_module


@pytest.fixture(autouse=True)
def isolate_svd_runtime(monkeypatch):
    """Keep fake GPU backends local to these tests and restore them on teardown."""
    torch = MagicMock()
    torch.cuda.is_available.return_value = False
    monkeypatch.setattr(svd_module, "DIFFUSERS_AVAILABLE", True)
    monkeypatch.setattr(svd_module, "torch", torch)
    monkeypatch.setattr(svd_module, "StableVideoDiffusionPipeline", MagicMock())
    monkeypatch.setattr(svd_module, "load_image", MagicMock(), raising=False)
    monkeypatch.setattr(svd_module, "export_to_video", MagicMock(), raising=False)


def test_svd_canvas_fit_preserves_portrait_geometry_without_stretching():
    class FakeImage:
        size = (800, 1200)

        def resize(self, size):
            self.resized_size = size
            return self

        def crop(self, box):
            self.crop_box = box
            return self

    image = FakeImage()
    output = _fit_image_to_svd_canvas(image)

    assert output is image
    assert image.resized_size == (1024, 1536)
    assert image.crop_box == (0, 480, 1024, 1056)


class TestSVDService:
    """SVD 服务测试类"""
    
    @pytest.fixture
    def mock_pipeline(self):
        """创建 Mock Pipeline"""
        pipeline = MagicMock()
        pipeline.to.return_value = pipeline
        pipeline.enable_model_cpu_offload = MagicMock()
        return pipeline
    
    @pytest.fixture
    def mock_gpu_utils(self):
        """Mock GPU 工具函数"""
        with patch('src.services.svd_service.is_gpu_available', return_value=False):
            with patch('src.services.svd_service.get_gpu_memory_info', return_value={
                'total': 24576.0,
                'used': 10240.0,
                'free': 14336.0
            }):
                with patch('src.services.svd_service.clear_gpu_cache'):
                    yield
    
    def test_init_success(self, mock_gpu_utils):
        """测试：成功初始化服务"""
        service = SVDService(
            model_path="test_model",
            num_frames=16,
            fps=8
        )
        
        assert service.model_path == "test_model"
        assert service.num_frames == 16
        assert service.fps == 8
        assert service.device == "cpu"  # GPU 不可用时使用 CPU
        assert service.is_loaded is False
    
    def test_load_model_success(self, mock_pipeline, mock_gpu_utils):
        """测试：成功加载模型"""
        with patch.object(svd_module, 'StableVideoDiffusionPipeline') as mock_svd:
            mock_svd.from_pretrained.return_value = mock_pipeline
            
            service = SVDService(model_path="test_model")
            service.load_model()
            
            assert service.is_loaded is True
            assert service.pipeline is not None
            mock_svd.from_pretrained.assert_called_once()
    
    def test_load_model_already_loaded(self, mock_pipeline, mock_gpu_utils):
        """测试：模型已加载时跳过"""
        with patch.object(svd_module, 'StableVideoDiffusionPipeline') as mock_svd:
            mock_svd.from_pretrained.return_value = mock_pipeline
            
            service = SVDService(model_path="test_model")
            service.load_model()
            service.load_model()  # 第二次调用
            
            # 验证只调用一次
            assert mock_svd.from_pretrained.call_count == 1
    
    def test_unload_model(self, mock_pipeline, mock_gpu_utils):
        """测试：卸载模型"""
        with patch.object(svd_module, 'StableVideoDiffusionPipeline') as mock_svd:
            mock_svd.from_pretrained.return_value = mock_pipeline
            
            service = SVDService(model_path="test_model")
            service.load_model()
            service.unload_model()
            
            assert service.pipeline is None
            assert service.is_loaded is False
    
    def test_check_gpu_memory_cpu_device(self, mock_gpu_utils):
        """测试：CPU 设备时总是返回 True"""
        service = SVDService(model_path="test_model")
        
        assert service.check_gpu_memory() is True
    
    def test_check_gpu_memory_sufficient(self):
        """测试：GPU 显存足够"""
        with patch('src.services.svd_service.is_gpu_available', return_value=True):
            with patch('src.services.svd_service.get_gpu_memory_info', return_value={
                'total': 24576.0,
                'used': 10240.0,
                'free': 14336.0
            }):
                service = SVDService(model_path="test_model")
                service.device = "cuda"
                
                assert service.check_gpu_memory(required_gb=8.0) is True
    
    def test_check_gpu_memory_insufficient(self):
        """测试：GPU 显存不足"""
        with patch('src.services.svd_service.is_gpu_available', return_value=True):
            with patch('src.services.svd_service.get_gpu_memory_info', return_value={
                'total': 24576.0,
                'used': 20480.0,
                'free': 4096.0
            }):
                service = SVDService(model_path="test_model")
                service.device = "cuda"
                
                assert service.check_gpu_memory(required_gb=8.0) is False
    
    def test_generate_video_image_not_found(self, mock_gpu_utils):
        """测试：输入图像不存在时抛出异常"""
        service = SVDService(model_path="test_model")
        
        with pytest.raises(FileNotFoundError):
            service.generate_video("nonexistent_image.png")
    
    def test_get_model_info(self, mock_gpu_utils):
        """测试：获取模型信息"""
        service = SVDService(
            model_path="test_model",
            num_frames=16,
            fps=8
        )
        
        info = service.get_model_info()
        
        assert info["model_path"] == "test_model"
        assert info["device"] == "cpu"
        assert info["num_frames"] == 16
        assert info["fps"] == 8
        assert info["is_loaded"] is False


class TestGlobalSVDService:
    """全局 SVD 服务测试类"""
    
    def setup_method(self):
        """每个测试前清理全局实例"""
        cleanup_svd_service()
    
    def teardown_method(self):
        """每个测试后清理全局实例"""
        cleanup_svd_service()
    
    def test_get_svd_service_singleton(self):
        """测试：全局服务实例是单例"""
        with patch('src.services.svd_service.is_gpu_available', return_value=False):
            # 获取两次实例
            service1 = get_svd_service()
            service2 = get_svd_service()
            
            # 验证是同一个实例
            assert service1 is service2
    
    def test_cleanup_svd_service(self):
        """测试：清理全局服务实例"""
        with patch('src.services.svd_service.is_gpu_available', return_value=False):
            # 获取实例
            service = get_svd_service()
            assert service is not None
            
            # 清理实例
            cleanup_svd_service()
            
            # 再次获取应该创建新实例
            service2 = get_svd_service()
            assert service2 is not service


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
