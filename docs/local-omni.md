# 使用 vLLM-Omni 生成 LTX-2.5 短镜头

项目通过 HTTP 连接独立的 GPU 推理服务。工作台使用已审核的分镜首帧。下方的单镜头脚本也能直接从文字生成。分镜图片、字幕、候选审核和合成沿用项目现有流程。

## 1. 在推理机启动服务

按 [vLLM-Omni 官方配方](https://github.com/vllm-project/vllm-omni/blob/main/recipes/LTX/LTX-2.5.md) 配置支持 LTX-2.5 的环境，确认可访问 [Diffusers 模型](https://huggingface.co/Lightricks/LTX-2.5-Diffusers) 和 [LTX-2.5 模型资源](https://huggingface.co/Lightricks/LTX-2.5)，阅读权重许可并在推理机完成登录。服务端使用单阶段蒸馏管线。下例参考官方 H100 80 GB 的 FP8 配置。项目原有的 12 GB ComfyUI 显存预算不适用于此服务，尚未验证 12 GB 显卡能运行这套配置。

```bash
vllm serve Lightricks/LTX-2.5-Diffusers \
  --omni --model-class-name LTX2DistilledOneStagePipeline \
  --quantization fp8 --diffusion-attention-backend CUDNN_ATTN \
  --host 127.0.0.1 --port 8098
```

## 2. 在项目中连接服务

将下列内容写入项目的 `.env`，重启 API 和 Celery worker。示例使用本机或本地转发端口。跨机部署时，确保 API 和 worker 都能访问同一个服务。首帧和提示词会发往该地址，跨机请使用受信任的加密连接。如服务启用 Bearer 鉴权，另设 `LOCAL_OMNI_API_KEY`，不要把密钥写入 URL 或提交到仓库。

```dotenv
LOCAL_OMNI_ENDPOINT=http://127.0.0.1:8098/v1/videos
LOCAL_OMNI_NATIVE_AUDIO=true
```

在项目详情页选择「vLLM-Omni / LTX-2.5」。需要全局默认时才设置 `GENERATION_PROVIDER=local_omni`。此引擎不支持 hybrid 回退。API 和 worker 需要 ffmpeg、ffprobe 与项目的视频质检依赖。就绪检查通过 `GET /v1/models` 核实模型名，无法验证显存余量、管线类型或实际生成质量。

## 3. 先验证一个镜头

在仓库根目录运行下面的命令，仅检查服务和模型，不提交生成任务。

```bash
python3 -c 'from src.services.local_omni_provider import LocalOmniProvider; LocalOmniProvider().check_model(); print("LTX-2.5 ready")'
```

下面的命令会实际提交一次推理，消耗 GPU 时间。使用新的输出文件名。把 `first` 改为本地 PNG、JPEG 或 WebP 图片路径即可验证图生视频，文件最大 32 MiB。

```bash
python3 - <<'PY'
from pathlib import Path
from src.services.generation_provider import VideoGenerationRequest
from src.services.local_omni_provider import LocalOmniProvider, prepare_omni_shot

first = None
output = Path("storage/smoke/ltx25.mp4")
if output.exists():
    raise SystemExit("Choose a new output path")
request = prepare_omni_shot(VideoGenerationRequest(
    prompt="A close-up of a ceramic cup on a table. Rain taps the window as the camera moves slowly forward.",
    reference_image=first,
    request_mode="first_frame" if first else "text_to_video",
    output_path=str(output), duration_seconds=2, seed=42,
    resolution="480p", generate_audio=True,
))
provider = LocalOmniProvider()
provider.check_model()
result = provider.generate_video(request)
print(result.output_path, result.metadata["video_sha256"])
PY
```

用相同首帧、提示词、时长和构图生成基线后，可运行 `python3 scripts/compare_video_baseline.py --candidate storage/smoke/ltx25.mp4 --baseline path/to/baseline.mp4 --output storage/smoke/comparison.json`。技术指标用于检查清晰度、运动和音画同步。人物一致性、表演和对白仍需人工对照。

## 4. 生产选项和重试

- 工作台默认 480p、24 fps、MP4。分辨率按 32 像素网格对齐。例如 768 × 1344 的竖屏项目，三档画布分别为 480 × 832、736 × 1280、1088 × 1920。先从 2 秒试起，输出帧数向上取到能覆盖目标时长的 8 的倍数加 1。2 秒请求为 49 帧，5 秒为 121 帧。分辨率和时长上限取决于推理机。
- 工作台「保留模型原声」会覆盖环境默认值。关闭后会移除内嵌音轨，合成可继续使用独立配音。开启时校验声音信号和同步情况。模型原声无法保证台词、音色或口型准确。
- 每个镜头只发送一张首帧和正向提示词。暂不支持尾帧约束、参考音频、多镜头请求、Draft、编辑和扩展。正式制作仍须通过项目原有的审核和交付检查。
- [异步任务接口](https://github.com/vllm-project/vllm-omni/blob/main/vllm_omni/entrypoints/openai/api_server.py) 返回编号后，程序轮询任务并从同一服务下载 MP4。默认轮询间隔 2 秒，最多 900 次或 1800 秒。取消时尝试删除对应的远端任务。下载文件限制为 512 MiB。
- 已取得编号时，使用「重试失败任务」保留首帧和配音。系统核对原始提交内容与已完成候选文件的哈希，继续轮询未完成的任务。文件发生变化时停止复用。远端完成但文件不合格时，候选策略可继续尝试其他种子。
- 提交期间断线且没有收到编号时，程序保留 `*.provider.pending.json` 并停止自动重发。先在推理服务核对作业，确认没有遗留任务后再移走该镜头的记录。直接删除未核实的记录可能导致重复生成。
