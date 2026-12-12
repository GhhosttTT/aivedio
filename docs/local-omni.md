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
- 对于剧本自动生成的角色、表演和动作要求，LTX 使用首帧和导演提示词引导生成。候选视频和最终镜头均检查首帧匹配、人物区分度、表演与运动证据。动作参考视频、表演驱动音频和指定帧位的关键帧需要支持这些输入的工作流。首帧引导无法保证精确复现表演或口型。
- [异步任务接口](https://github.com/vllm-project/vllm-omni/blob/main/vllm_omni/entrypoints/openai/api_server.py) 返回编号后，程序轮询任务并从同一服务下载 MP4。默认轮询间隔 2 秒，最多 900 次或 1800 秒。取消时尝试删除对应的远端任务。下载文件限制为 512 MiB。
- 已取得编号时，使用「重试失败任务」保留首帧和配音。系统核对原始提交内容与已完成候选文件的哈希，继续轮询未完成的任务。文件发生变化时停止复用。远端完成但文件不合格时，候选策略可继续尝试其他种子。
- 提交期间断线且没有收到编号时，程序保留 `*.provider.pending.json` 并停止自动重发。先在推理服务核对作业，确认没有遗留任务后再移走该镜头的记录。直接删除未核实的记录可能导致重复生成。

## 5. 用独立样片完成生产验收

首次验证可直接生成一条角色动作或反应镜头，无需创建整集任务。正式制作仍要求至少 16 个分镜。工作台选择 LTX 后冻结生产配置，系统会单独保存 `production_workflow_profile.local_omni.json`，保留分镜图、角色参考图、空间控制、候选数量和审核标准。原有 ComfyUI 视频配置可继续使用。

以下命令以 480p 为例，在项目根目录执行。先按[本地样片说明](local-generation-3060.md)配置图片工作流与视觉审核服务，复制 `examples/local_generation_cases.json` 到本机工作目录。在副本的双人镜头中，按左右顺序填写两张角色参考图的 `character_references`。将下方路径改为本机的用例文件与有权使用的对照视频。

```bash
out="$PWD/storage/validation-omni/480p"
cases="/path/to/local_generation_cases.json"
baseline="/path/to/seedance-reaction.mp4"
python3 -m scripts.validate_local_generation preflight --output "$out"
python3 -m scripts.validate_local_generation preflight-production-video \
  --provider local_omni --resolution 480p --output "$out"
python3 -m scripts.validate_local_generation render-images --cases "$cases" \
  --production-search --quality-mode ultra --optimization-mode quality --output "$out"
python3 -m scripts.validate_local_generation review-images --output "$out"
```

确认 `reaction.png` 通过审核后再运行下面的命令。候选生成和复审会占用 GPU，实际请求数取决于质量配置、候选去重和重试。请保留所有输出。若已有 `omni-shot` 目录，先核对未完成的推理任务并归档上次输出。

```bash
python3 -m scripts.validate_local_generation render-omni-sample \
  --first-frame "$out/reaction.png" --duration 3 --resolution 480p \
  --description "她看着信封，愣了一下，缓慢抬眼，镜头轻轻推近。" --output "$out"
python3 -m scripts.validate_local_generation compare-baseline \
  --candidate "$out/omni-shot/clip.mp4" --baseline "$baseline" --output "$out"
python3 -m scripts.validate_local_generation manual-review-template --output "$out"
```

逐张检查分镜图，观看完整样片和对照图，将人工评分与依据写入 `$out/manual_review.json`。模板中的 `clip.candidate_video` 应指向 `omni-shot/clip.mp4`。然后生成汇总和验收包。

```bash
python3 -m scripts.validate_local_generation summarize --output "$out"
python3 -m scripts.validate_local_generation acceptance-package --output "$out"
```

只有同一条样片通过生成检查、视觉审核、基准对比和人工复核，其他质量要求也全部满足，汇总才会进入 `ready_for_seed_dance_candidate`。切换服务地址、模型参数或分辨率后要重新验证。选择 720p 或 1080p 时同步修改分辨率参数与输出目录。相同地址上的服务若更换了权重或量化方式，客户端无法自动识别，需要主动重跑。样片通过只说明这次测试达标，整集人物连续性、多人表演和口型仍需单独复核。
