"""
ComfyUI 服务单元测试

测试 ComfyUIService 的核心功能
"""

import pytest
import json
import sys
from unittest.mock import Mock, patch, MagicMock
from pathlib import Path

import httpx

from src.services.comfyui_service import (
    ComfyUIService,
    ComfyUIError,
    get_comfyui_service,
    cleanup_comfyui_service
)


class TestComfyUIService:
    """ComfyUI 服务测试类"""
    
    @pytest.fixture
    def mock_workflow_config(self, tmp_path):
        """创建临时工作流配置文件"""
        workflow_config = {
            "workflow": {
                "name": "Test Workflow",
                "version": "1.0.0"
            },
            "nodes": {
                "checkpoint_loader": {
                    "class_type": "CheckpointLoaderSimple",
                    "inputs": {"ckpt_name": "test.safetensors"}
                },
                "clip_text_encode_positive": {
                    "class_type": "CLIPTextEncode",
                    "inputs": {"text": "", "clip": ["checkpoint_loader", 1]}
                },
                "clip_text_encode_negative": {
                    "class_type": "CLIPTextEncode",
                    "inputs": {"text": "bad", "clip": ["checkpoint_loader", 1]}
                },
                "empty_latent_image": {
                    "class_type": "EmptyLatentImage",
                    "inputs": {"width": 1024, "height": 1024, "batch_size": 1}
                },
                "ksampler": {
                    "class_type": "KSampler",
                    "inputs": {
                        "seed": 0,
                        "steps": 20,
                        "cfg": 7.0,
                        "sampler_name": "euler",
                        "scheduler": "normal",
                        "denoise": 1.0,
                        "model": ["checkpoint_loader", 0],
                        "positive": ["clip_text_encode_positive", 0],
                        "negative": ["clip_text_encode_negative", 0],
                        "latent_image": ["empty_latent_image", 0]
                    }
                },
                "vae_decode": {
                    "class_type": "VAEDecode",
                    "inputs": {
                        "samples": ["ksampler", 0],
                        "vae": ["checkpoint_loader", 2]
                    }
                },
                "save_image": {
                    "class_type": "SaveImage",
                    "inputs": {
                        "filename_prefix": "test",
                        "images": ["vae_decode", 0]
                    }
                }
            },
            "negative_prompt": {
                "default": "bad quality, low quality"
            }
        }
        
        config_file = tmp_path / "workflow.json"
        with open(config_file, 'w') as f:
            json.dump(workflow_config, f)
        
        return str(config_file)
    
    @pytest.fixture
    def mock_http_client(self):
        """创建 Mock HTTP 客户端"""
        return MagicMock()
    
    def test_init_success(self, mock_workflow_config, mock_http_client):
        """测试：成功初始化服务"""
        with patch('src.services.comfyui_service.httpx.Client', return_value=mock_http_client):
            service = ComfyUIService(
                base_url="http://test:8188",
                workflow_path=mock_workflow_config
            )
            
            assert service.base_url == "http://test:8188"
            config = service.workflow_manager.get_current_workflow()
            assert config.workflow.name == "Test Workflow"
    
    def test_init_workflow_not_found(self):
        """测试：工作流配置文件不存在时抛出异常"""
        with pytest.raises(ComfyUIError, match="加载工作流配置失败"):
            ComfyUIService(workflow_path="nonexistent.json")
    
    def test_check_status_success(self, mock_workflow_config, mock_http_client):
        """测试：检查服务状态成功"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_http_client.get.return_value = mock_response
        
        with patch('src.services.comfyui_service.httpx.Client', return_value=mock_http_client):
            service = ComfyUIService(workflow_path=mock_workflow_config)
            
            assert service.check_status() is True
    
    def test_generate_image_empty_prompt(self, mock_workflow_config, mock_http_client):
        """测试：空提示词时抛出异常"""
        with patch('src.services.comfyui_service.httpx.Client', return_value=mock_http_client):
            service = ComfyUIService(workflow_path=mock_workflow_config)
            
            with pytest.raises(ValueError, match="提示词不能为空"):
                service.generate_image(prompt="")
    
    def test_build_workflow(self, mock_workflow_config, mock_http_client, monkeypatch):
        """测试：构建工作流"""
        from src.config import settings

        # The fixture intentionally omits FaceDetailer; isolate the test from
        # a developer machine's optional production setting.
        monkeypatch.setattr(settings, "FACE_DETAILER_ENABLED", False)
        with patch('src.services.comfyui_service.httpx.Client', return_value=mock_http_client):
            service = ComfyUIService(workflow_path=mock_workflow_config)
            
            workflow = service._build_workflow(
                prompt="test prompt",
                negative_prompt="bad",
                width=512,
                height=512,
                steps=15,
                cfg_scale=6.0,
                seed=12345
            )
            
            # 验证工作流结构
            sampler = next(n["inputs"] for n in workflow.values() if n["class_type"] == "KSampler")
            assert workflow[sampler["positive"][0]]["inputs"]["text"] == "test prompt"
            assert workflow[sampler["negative"][0]]["inputs"]["text"] == "bad"
            latent = workflow[sampler["latent_image"][0]]["inputs"]
            assert (latent["width"], latent["height"]) == (512, 512)
            assert (sampler["steps"], sampler["cfg"], sampler["seed"]) == (15, 6.0, 12345)

    def test_video_workflow_replaces_motion_quality_placeholders(self, mock_workflow_config, mock_http_client):
        """测试：视频工作流可接收 motion/noise 调参占位符"""
        with patch('src.services.comfyui_service.httpx.Client', return_value=mock_http_client):
            service = ComfyUIService(workflow_path=mock_workflow_config)

            workflow = {
                "1": {
                    "class_type": "VideoSampler",
                    "inputs": {
                        "motion_bucket_id": "{motion_bucket_id}",
                        "noise_aug_strength": "{noise_aug_strength}",
                        "seed": "{seed}",
                        "quality_mode": "{quality_mode}",
                        "repair_action": "{repair_action}",
                        "quality_pipeline_json": "{quality_pipeline_json}",
                        "quality_pipeline_stages": "{quality_pipeline_stages}",
                        "spatial_plan_json": "{spatial_plan_json}",
                        "spatial_control_references_json": "{spatial_control_references_json}",
                        "spatial_scene_contract_hash": "{spatial_scene_contract_hash}",
                        "continuity_reference_image": "{continuity_reference_image}",
                        "continuity_reference_fallback": "{continuity_reference_fallback}",
                        "reference_images_json": "{reference_images_json}",
                        "reference_videos_json": "{reference_videos_json}",
                        "reference_audios_json": "{reference_audios_json}",
                        "steps": "{steps}",
                        "cfg": "{cfg}",
                    },
                }
            }
            replaced = service._replace_workflow_placeholders(workflow, {
                "motion_bucket_id": 96,
                "noise_aug_strength": 0.012,
                "seed": 42,
                "quality_mode": "seed_dance_reference",
                "repair_action": "refine_video_commercial_aesthetic",
                "quality_pipeline_json": "{\"stages\": [\"platform_reference_gap_repair\"]}",
                "quality_pipeline_stages": "platform_reference_gap_repair",
                "spatial_plan_json": "{\"camera_angle\": \"over_shoulder\"}",
                "spatial_control_references_json": "{\"pose_reference_prompt\": \"locked\"}",
                "spatial_scene_contract_hash": "scene-hash",
                "continuity_reference_image": "previous-last-frame.png",
                "continuity_reference_fallback": "",
                "reference_images_json": "[\"uploaded/scene.png\"]",
                "reference_videos_json": "[\"previous.mp4\"]",
                "reference_audios_json": "[\"dialogue.wav\"]",
                "steps": 40,
                "cfg": 5.0,
            })

            assert replaced["1"]["inputs"]["motion_bucket_id"] == 96
            assert replaced["1"]["inputs"]["noise_aug_strength"] == 0.012
            assert replaced["1"]["inputs"]["seed"] == 42
            assert replaced["1"]["inputs"]["quality_mode"] == "seed_dance_reference"
            assert replaced["1"]["inputs"]["repair_action"] == "refine_video_commercial_aesthetic"
            assert "platform_reference_gap_repair" in replaced["1"]["inputs"]["quality_pipeline_json"]
            assert replaced["1"]["inputs"]["quality_pipeline_stages"] == "platform_reference_gap_repair"
            assert "over_shoulder" in replaced["1"]["inputs"]["spatial_plan_json"]
            assert "pose_reference_prompt" in replaced["1"]["inputs"]["spatial_control_references_json"]
            assert replaced["1"]["inputs"]["spatial_scene_contract_hash"] == "scene-hash"
            assert replaced["1"]["inputs"]["continuity_reference_image"] == "previous-last-frame.png"
            assert replaced["1"]["inputs"]["continuity_reference_fallback"] == ""
            assert replaced["1"]["inputs"]["reference_videos_json"] == "[\"previous.mp4\"]"
            assert replaced["1"]["inputs"]["reference_audios_json"] == "[\"dialogue.wav\"]"
            assert replaced["1"]["inputs"]["steps"] == 40
            assert replaced["1"]["inputs"]["cfg"] == 5.0

    def test_video_specific_canvas_placeholder_wins_over_public_canvas(self, mock_workflow_config, mock_http_client):
        """SVD must keep its native landscape conditioning canvas."""
        with patch('src.services.comfyui_service.httpx.Client', return_value=mock_http_client):
            service = ComfyUIService(workflow_path=mock_workflow_config)
            workflow = {
                "1": {
                    "class_type": "SVD_img2vid_Conditioning",
                    "inputs": {
                        "width": "{video_width}",
                        "height": "{video_height}",
                        "video_frames": "{video_frames}",
                    },
                }
            }
            replaced = service._replace_workflow_placeholders(workflow, {
                "width": 768,
                "height": 1344,
                "video_width": 1024,
                "video_height": 576,
                "video_frames": 25,
            })

            assert replaced["1"]["inputs"] == {
                "width": 1024,
                "height": 576,
                "video_frames": 25,
            }

    def test_video_workflow_uploads_distinct_reference_images(self, mock_workflow_config, mock_http_client, tmp_path, monkeypatch):
        with patch('src.services.comfyui_service.httpx.Client', return_value=mock_http_client):
            service = ComfyUIService(workflow_path=mock_workflow_config)
            workflow_path = tmp_path / "video.json"
            workflow_path.write_text(json.dumps({
                "1": {"class_type": "ReferenceStack", "inputs": {"images": "{reference_images_json}"}},
            }), encoding="utf-8")
            uploaded = []
            monkeypatch.setattr(service, "_upload_reference_image", lambda path: uploaded.append(path) or f"uploaded/{Path(path).name}")
            monkeypatch.setattr(service, "preflight", lambda _workflow: None)
            monkeypatch.setattr(service, "_run_submitted_job", lambda *args, **kwargs: str(tmp_path / "scene.mp4"))

            service.generate_video(
                prompt="identity-preserving shot",
                reference_image=str(tmp_path / "opening.png"),
                reference_images=[str(tmp_path / "opening.png"), str(tmp_path / "character.png")],
                output_path=str(tmp_path / "scene.mp4"),
                workflow_path=str(workflow_path),
            )

            assert uploaded == [str(tmp_path / "opening.png"), str(tmp_path / "character.png")]

    def test_video_workflow_rejects_unbound_media_references(self, mock_workflow_config, mock_http_client, tmp_path):
        with patch('src.services.comfyui_service.httpx.Client', return_value=mock_http_client):
            service = ComfyUIService(workflow_path=mock_workflow_config)
            workflow_path = tmp_path / "video.json"
            workflow_path.write_text(json.dumps({"1": {"class_type": "VideoSampler", "inputs": {}}}), encoding="utf-8")

            with pytest.raises(ComfyUIError, match="reference_videos_json"):
                service.generate_video(
                    prompt="reference video",
                    reference_image=str(tmp_path / "opening.png"),
                    reference_videos=[str(tmp_path / "previous.mp4")],
                    output_path=str(tmp_path / "scene.mp4"),
                    workflow_path=str(workflow_path),
                )

    def test_video_workflow_rejects_missing_bound_media(self, mock_workflow_config, mock_http_client, tmp_path):
        with patch('src.services.comfyui_service.httpx.Client', return_value=mock_http_client):
            service = ComfyUIService(workflow_path=mock_workflow_config)
            workflow_path = tmp_path / "video.json"
            workflow_path.write_text(json.dumps({
                "1": {"class_type": "ReferenceStack", "inputs": {
                    "videos": "{reference_videos_json}",
                    "audios": "{reference_audios_json}",
                }},
            }), encoding="utf-8")

            with pytest.raises(ComfyUIError, match="参考视频不存在"):
                service.generate_video(
                    prompt="validated references",
                    reference_image=str(tmp_path / "opening.png"),
                    reference_videos=[str(tmp_path / "missing.mp4")],
                    output_path=str(tmp_path / "scene.mp4"),
                    workflow_path=str(workflow_path),
                )

    def test_video_workflow_uploads_video_and_audio_references(self, mock_workflow_config, mock_http_client, tmp_path, monkeypatch):
        with patch('src.services.comfyui_service.httpx.Client', return_value=mock_http_client):
            service = ComfyUIService(workflow_path=mock_workflow_config)
            workflow_path = tmp_path / "video.json"
            workflow_path.write_text(json.dumps({
                "1": {"class_type": "ReferenceStack", "inputs": {
                    "videos": "{reference_videos_json}",
                    "audios": "{reference_audios_json}",
                }},
            }), encoding="utf-8")
            opening = tmp_path / "opening.png"
            previous = tmp_path / "previous.mp4"
            dialogue = tmp_path / "dialogue.wav"
            for path in (opening, previous, dialogue):
                path.write_bytes(b"media")
            uploaded = []
            monkeypatch.setattr(service, "_upload_input_media", lambda path: uploaded.append(path) or f"input/{Path(path).name}")
            monkeypatch.setattr(service, "preflight", lambda _workflow: None)
            monkeypatch.setattr(service, "_run_submitted_job", lambda *args, **kwargs: str(tmp_path / "scene.mp4"))

            service.generate_video(
                prompt="multimodal shot",
                reference_image=str(opening),
                reference_videos=[str(previous)],
                reference_audios=[str(dialogue)],
                output_path=str(tmp_path / "scene.mp4"),
                workflow_path=str(workflow_path),
            )

            assert uploaded == [str(opening), str(previous), str(dialogue)]

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"end_image": "end.png"}, "last_frame"),
            ({"continuity_reference_image": "previous.png"}, "连续帧"),
            ({"shot_plan": {"spatial_plan": {"camera_angle": "low"}}}, "spatial_plan_json"),
        ],
    )
    def test_video_workflow_rejects_unbound_control_contracts(self, mock_workflow_config, mock_http_client, tmp_path, kwargs, message):
        with patch('src.services.comfyui_service.httpx.Client', return_value=mock_http_client):
            service = ComfyUIService(workflow_path=mock_workflow_config)
            workflow_path = tmp_path / "video.json"
            workflow_path.write_text(json.dumps({"1": {"class_type": "VideoSampler", "inputs": {}}}), encoding="utf-8")

            with pytest.raises(ComfyUIError, match=message):
                service.generate_video(
                    prompt="controlled shot",
                    reference_image=str(tmp_path / "opening.png"),
                    output_path=str(tmp_path / "scene.mp4"),
                    workflow_path=str(workflow_path),
                    **kwargs,
                )

    def test_video_workflow_uses_opening_frame_for_first_shot_continuity(self, mock_workflow_config, mock_http_client, tmp_path, monkeypatch):
        with patch('src.services.comfyui_service.httpx.Client', return_value=mock_http_client):
            service = ComfyUIService(workflow_path=mock_workflow_config)
            workflow_path = tmp_path / "video.json"
            workflow_path.write_text(json.dumps({
                "1": {"class_type": "LoadImage", "inputs": {"image": "{continuity_reference_image}"}},
            }), encoding="utf-8")
            uploaded = []
            monkeypatch.setattr(service, "_upload_reference_image", lambda path: uploaded.append(path) or f"uploaded/{Path(path).name}")
            monkeypatch.setattr(service, "preflight", lambda _workflow: None)
            monkeypatch.setattr(service, "_run_submitted_job", lambda *args, **kwargs: str(tmp_path / "scene.mp4"))

            service.generate_video(
                prompt="first shot",
                reference_image=str(tmp_path / "opening.png"),
                output_path=str(tmp_path / "scene.mp4"),
                workflow_path=str(workflow_path),
            )

            assert uploaded == [str(tmp_path / "opening.png")]

    def test_prompt_only_spatial_plan_requires_matching_directive(self, mock_workflow_config, tmp_path, monkeypatch):
        from src.services.generation_provider import _spatial_prompt_directive

        service = ComfyUIService(workflow_path=mock_workflow_config)
        workflow_path = tmp_path / "video.json"
        workflow_path.write_text(json.dumps({
            "1": {"class_type": "CLIPTextEncode", "inputs": {"text": "{prompt}"}},
            "2": {"class_type": "SaveVideo", "inputs": {"filename_prefix": "{output_prefix}"}},
        }), encoding="utf-8")
        plan = {"spatial_plan": {"camera_angle": "eye level", "control_references": {
            "pose_reference_prompt": "stable pose",
        }}}
        monkeypatch.setattr(service, "preflight", lambda _workflow: None)
        monkeypatch.setattr(service, "_upload_reference_image", lambda _path: "opening.png")
        monkeypatch.setattr(service, "_run_submitted_job", lambda *_args: "clip.mp4")
        options = dict(reference_image="opening.png", output_path=str(tmp_path / "clip.mp4"),
                       workflow_path=str(workflow_path), shot_plan=plan)
        assert service.generate_video(prompt=_spatial_prompt_directive(plan), **options) == "clip.mp4"
        with pytest.raises(ComfyUIError, match="空间"):
            service.generate_video(prompt="unrelated", **options)
        plan["spatial_plan"]["control_references"]["pose_image"] = "pose.png"
        with pytest.raises(ComfyUIError, match="动作控制参考"):
            service.generate_video(prompt=_spatial_prompt_directive(plan), **options)

    def test_wan_workflow_allows_upstream_character_reference_contract(self, mock_workflow_config, mock_http_client, tmp_path, monkeypatch):
        """Wan uses the identity-conditioned keyframe when native multi-reference is absent."""
        service = ComfyUIService(workflow_path=mock_workflow_config)
        workflow_path = tmp_path / "wan.json"
        workflow_path.write_text(json.dumps({
            "1": {"class_type": "WanFirstLastFrameToVideo", "inputs": {
                "start_image": "{reference_image}",
                "end_image": "{end_image}",
                "prompt": "{prompt}",
            }},
            "2": {"class_type": "SaveVideo", "inputs": {"filename_prefix": "{output_prefix}"}},
        }), encoding="utf-8")
        monkeypatch.setattr(service, "preflight", lambda _workflow: None)
        monkeypatch.setattr(service, "_resolve_video_workflow_path", lambda _path=None: str(workflow_path))
        monkeypatch.setattr(service, "_upload_reference_image", lambda path: Path(path).name)
        monkeypatch.setattr(service, "_run_submitted_job", lambda *args, **kwargs: str(tmp_path / "scene.mp4"))
        monkeypatch.setattr(
            "src.services.comfyui_service.inspect_local_video_workflow",
            lambda _workflow: {"model_family": "wan2.1"},
        )
        result = service.generate_video(
            prompt="a woman turns",
            reference_image=str(tmp_path / "scene.png"),
            reference_images=[str(tmp_path / "scene.png"), str(tmp_path / "character.png")],
            output_path=str(tmp_path / "scene.mp4"),
            workflow_path=str(workflow_path),
        )
        assert result.endswith("scene.mp4")

    def test_wan_without_end_frame_switches_to_native_image_to_video(self, mock_workflow_config, tmp_path, monkeypatch):
        service = ComfyUIService(workflow_path=mock_workflow_config)
        workflow_path = tmp_path / "wan.json"
        workflow_path.write_text(json.dumps({
            "1": {"class_type": "WanFirstLastFrameToVideo", "inputs": {
                "start_image": "{reference_image}",
                "end_image": "{end_image}",
                "clip_vision_start_image": ["3", 0],
                "clip_vision_end_image": "{end_image}",
            }},
            "2": {"class_type": "SaveVideo", "inputs": {"filename_prefix": "{output_prefix}"}},
            "3": {"class_type": "CLIPVisionEncode", "inputs": {"image": "{continuity_reference_image}"}},
        }), encoding="utf-8")
        submitted = []
        monkeypatch.setattr(service, "preflight", lambda _workflow: None)
        monkeypatch.setattr(service, "_resolve_video_workflow_path", lambda _path=None: str(workflow_path))
        monkeypatch.setattr(service, "_upload_reference_image", lambda path: Path(path).name)
        monkeypatch.setattr(
            service,
            "_run_submitted_job",
            lambda workflow, *args, **kwargs: submitted.append(workflow) or str(tmp_path / "scene.mp4"),
        )
        monkeypatch.setattr(
            "src.services.comfyui_service.inspect_local_video_workflow",
            lambda workflow: {"model_family": "wan2.1"},
        )

        service.generate_video(
            prompt="a woman turns",
            reference_image=str(tmp_path / "scene.png"),
            continuity_reference_image=str(tmp_path / "tail.png"),
            output_path=str(tmp_path / "scene.mp4"),
            workflow_path=str(workflow_path),
        )

        node = submitted[0]["1"]
        assert node["class_type"] == "WanImageToVideo"
        assert "end_image" not in node["inputs"]
        assert "clip_vision_end_image" not in node["inputs"]
        assert node["inputs"]["clip_vision_output"] == ["3", 0]
        assert submitted[0]["3"]["inputs"]["image"] == "tail.png"
        assert "clip_vision_start_image" not in node["inputs"]

    def test_wan_frame_count_covers_requested_duration(self, mock_workflow_config, tmp_path, monkeypatch):
        service = ComfyUIService(workflow_path=mock_workflow_config)
        workflow_path = tmp_path / "wan.json"
        workflow_path.write_text(json.dumps({
            "1": {"class_type": "WanImageToVideo", "inputs": {
                "start_image": "{reference_image}", "length": "{video_frames}",
            }},
            "2": {"class_type": "SaveVideo", "inputs": {"filename_prefix": "{output_prefix}"}},
        }), encoding="utf-8")
        submitted = []
        monkeypatch.setattr(service, "preflight", lambda _workflow: None)
        monkeypatch.setattr(service, "_upload_reference_image", lambda path: Path(path).name)
        monkeypatch.setattr(service, "_run_submitted_job", lambda graph, *args: submitted.append(graph) or "clip.mp4")
        service.generate_video(prompt="motion", reference_image="opening.png", output_path=str(tmp_path / "clip.mp4"),
                               workflow_path=str(workflow_path), duration_seconds=3.6, fps=25)
        assert submitted[0]["1"]["inputs"]["length"] == 93

    def test_video_workflow_normalizes_legacy_negative_seed(self, mock_workflow_config, mock_http_client, tmp_path, monkeypatch):
        with patch('src.services.comfyui_service.httpx.Client', return_value=mock_http_client):
            monkeypatch.setattr('src.services.comfyui_service.secrets.randbelow', lambda _limit: 123456)
            service = ComfyUIService(workflow_path=mock_workflow_config)
            workflow_path = tmp_path / "video.json"
            workflow_path.write_text(json.dumps({
                "1": {"class_type": "KSampler", "inputs": {"seed": "{seed}"}},
            }), encoding="utf-8")
            submitted = []
            monkeypatch.setattr(service, "_upload_reference_image", lambda path: "uploaded/opening.png")
            monkeypatch.setattr(service, "preflight", lambda _workflow: None)
            monkeypatch.setattr(
                service,
                "_run_submitted_job",
                lambda workflow, *args, **kwargs: submitted.append(workflow) or str(tmp_path / "scene.mp4"),
            )

            service.generate_video(
                prompt="seed compatibility",
                reference_image=str(tmp_path / "opening.png"),
                seed=-1,
                output_path=str(tmp_path / "scene.mp4"),
                workflow_path=str(workflow_path),
            )

            assert submitted[0]["1"]["inputs"]["seed"] == 123457

    def test_explicit_ltx_selects_ready_ltx_workflow(self, mock_workflow_config, tmp_path, monkeypatch):
        service = ComfyUIService(workflow_path=mock_workflow_config)
        ltx_path = tmp_path / "ltx.json"
        wan_path = tmp_path / "wan.json"
        ltx_path.write_text(json.dumps({
            "1": {"class_type": "LTXVImgToVideo", "inputs": {"image": "{reference_image}"}},
            "2": {"class_type": "SaveVideo", "inputs": {"filename_prefix": "{output_prefix}"}},
        }), encoding="utf-8")
        wan_path.write_text(json.dumps({
            "1": {"class_type": "WanImageToVideo", "inputs": {"image": "{reference_image}"}},
        }), encoding="utf-8")
        monkeypatch.setattr("src.services.comfyui_service.settings.COMFYUI_LTX_VIDEO_WORKFLOW_PATH", str(ltx_path))
        monkeypatch.setattr("src.services.comfyui_service.settings.COMFYUI_WAN_VIDEO_WORKFLOW_PATH", str(wan_path))
        monkeypatch.setattr("src.services.comfyui_service.settings.LOCAL_VIDEO_MODEL", "ltx")
        monkeypatch.delenv("LOCAL_VIDEO_MODEL", raising=False)
        monkeypatch.delenv("COMFYUI_LTX_VIDEO_WORKFLOW_PATH", raising=False)
        monkeypatch.delenv("COMFYUI_WAN_VIDEO_WORKFLOW_PATH", raising=False)
        monkeypatch.setattr(service, "_workflow_models_available", lambda _workflow: True)

        assert service._resolve_video_workflow_path() == str(ltx_path)

    def test_ltx_video_uses_native_frame_length_and_legacy_aliases(self, mock_workflow_config, tmp_path, monkeypatch):
        service = ComfyUIService(workflow_path=mock_workflow_config)
        workflow_path = tmp_path / "ltxv.json"
        workflow_path.write_text(json.dumps({
            "1": {"class_type": "LTXVImgToVideo", "inputs": {
                "image": "{reference_image}",
                "width": "{video_width}",
                "height": "{video_height}",
                "length": "{video_frames}",
            }},
            "2": {"class_type": "SaveVideo", "inputs": {
                "fps": "{video_fps}",
                "filename_prefix": "{output_prefix}",
            }},
        }), encoding="utf-8")
        submitted = []
        monkeypatch.setattr(service, "preflight", lambda _workflow: None)
        monkeypatch.setattr(service, "_upload_reference_image", lambda path: Path(path).name)
        monkeypatch.setattr(
            service,
            "_run_submitted_job",
            lambda workflow, *args, **kwargs: submitted.append(workflow) or str(tmp_path / "scene.mp4"),
        )

        service.generate_video(
            prompt="a slow camera move",
            reference_image=str(tmp_path / "opening.png"),
            output_path=str(tmp_path / "scene.mp4"),
            workflow_path=str(workflow_path),
            width=512,
            height=768,
            duration_seconds=2.0,
            fps=8,
            seed=7,
        )

        assert submitted[0]["1"]["inputs"]["width"] == 512
        assert submitted[0]["1"]["inputs"]["height"] == 768
        assert submitted[0]["1"]["inputs"]["length"] == 17
        assert submitted[0]["2"]["inputs"]["fps"] == 8


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
