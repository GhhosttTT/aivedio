# 在 Mac 上准备 LTX-Video 本地试片

本地试片使用 LTX-Video 2B 0.9.6 蒸馏版，和工作台的 LTX-2.5 工作流独立。常规启动、正式生成和审核不会自动下载或切换模型。

## 准备文件

在项目根目录执行。总下载量约 11.24 GB，建议预留至少 13 GB 磁盘空间。默认目录 `models/ltx-preview/` 已被 Git 忽略。

```bash
python3 -m scripts.setup_ltx_preview --download --source modelscope
python3 -m scripts.setup_ltx_preview --check
```

也可使用 `--source huggingface`（默认）。两个源对应同一组 SHA-256。用 `--model-dir` 指定其他目录时，请在校验时也带上同一路径。离线检查不创建文件，不联网，全部通过时退出码为 0。

下载中断后重新执行下载命令，可切换来源。支持 Range 的服务会从 `.part` 续传。如果来源只能返回完整文件，就另用临时目录下载，失败时保留原断点。校验通过后才发布到正式文件名。程序会保留同名旧文件。下载后校验失败的断点会移到同目录的 `.invalid-*` 文件夹，重新执行即可。若已存在的正式文件校验失败，请先移走该文件再重试。请在支持硬链接的本地磁盘上执行。

## 文件来源

- [Lightricks 蒸馏权重](https://huggingface.co/Lightricks/LTX-Video/blob/main/ltxv-2b-0.9.6-distilled-04-25.safetensors) 包含视频模型、编解码器和采样时间表。
- [Diffusers 格式配置和分词器](https://huggingface.co/Lightricks/LTX-Video-0.9.5/tree/main) 只提供网络结构参数和分词文件。
- [FP8 T5-XXL 文本编码器](https://huggingface.co/comfyanonymous/flux_text_encoders) 单独加载。

[文件清单](../src/services/ltx_preview_assets.py) 固定了两套源的提交、文件大小和 SHA-256。使用或分发权重前请查看上游模型许可。

## 从第一帧生成无声试片

需要 Python 3.10 或 3.11、FFmpeg（含 libx264）、ffprobe、支持 BF16 的 PyTorch MPS 和上面的 8 个文件。在独立环境中安装项目和附加依赖。

```bash
python3 -m pip install -e '.[preview]'
python3 -m scripts.render_ltx_preview --first-frame frame.png \
  --prompt "An adult woman watches the setting sun at the coast. Wind lifts her hair. Small waves roll ashore. The camera slowly moves closer." \
  --output-dir storage/ltx-previews/coast-01 --width 512 --height 288 --frames 49 --seed 42
```

- 默认使用 MPS。可以显式指定 `--device cpu` 使用 FP32，内存和时间开销较高。不会自动切换设备或调用云端服务。
- 输入为 PNG、JPEG 或静态 WebP，最多 32 MiB 和 2000 万像素。按 EXIF 调整方向后居中裁切。建议用英文描述具体动作和相机移动，最多 256 个 T5 词元。
- 宽高为 192 到 640 之间的 32 倍数，总像素不超过 640 × 352。支持横竖屏，固定 24 fps，帧数可选 25、49、73。显存不足时可先尝试 384 × 224 和 25 帧。
- 逐层展开 FP8 文本编码器，分阶段加载图像编码器、视频模型和解码器。按 [Lightricks 的蒸馏配置](https://github.com/Lightricks/LTX-Video/blob/main/configs/ltxv-2b-0.9.6-distilled.yaml) 采用 8 步随机采样和解码参数。固定种子方便复测，不保证跨设备逐像素相同。
- 输出目录必须是新目录，并位于项目的 `storage/projects` 之外。得到 `keyframe.png`、`preview.mp4`、`preview.json`。报告包含提示词、输入与输出哈希、模型哈希、推理设置、全帧技术指标和首帧对比。分享报告前请检查提示词和场景信息。
- 黑屏、零运动、帧数错误或无法读取全部帧会导致生成失败。首帧评分仅衡量颜色分布和像素差异。试片没有音频、口型驱动或正式审核记录，不能据此判断角色一致性或成片达标。

## 控制转头、表情和动作节奏

首帧确定开场，可以再提供最多三张参考图。以下命令用最后一帧的笑脸引导转头，在 24 fps 下输出 73 帧。

```bash
python3 -m scripts.render_ltx_preview --first-frame coast.png --last-frame smile.png \
  --prompt "She turns toward the camera, looks into the lens and smiles. The wind lifts her hair." \
  --frames 73 --seed 2026 --output-dir storage/ltx-previews/turn-01
```

需要先转头再回望时，用 `--keyframe 36 smile.png --last-frame coast.png` 替换上例的尾帧参数，并调整提示词。要延长笑容，可改用 `--keyframe 24 smile.png --keyframe 48 smile.png --last-frame coast.png`，并检查是否出现过长的停顿。帧索引从 0 开始，73 帧的最后一帧是 72。额外参考图索引不能重复，也不能覆盖 0。每张图单独编码，在指定时间参与全部采样步骤。中间帧不必对齐到 8 的倍数。所有输出帧均由模型解码，目标图只提供引导，不能保证逐像素重现。

额外保存 `keyframe-NNN.png` 和 `preview.json` 中的 `guidance`。记录中包含原图及裁切图哈希、目标时间和实际 MP4 对应帧的比较结果。颜色和像素差只能衡量画面整体偏差，不能证明表演准确。对照实验请固定首帧、分辨率、帧数、提示词和种子。加入参考图时保留原始视频噪声流，各个时间点的参考图有独立噪声流。额外图片会增加计算量和内存消耗。

### 让尾帧主要引导人物

如果首尾参考图的背景几乎相同，整幅图参与引导可能使水面等背景接近静止。人物在画面右上方时，可以在前面的命令中加上 `--guide-region 0.55 0 0.92 0.63`，换一个输出目录做对照。请按实际构图调整矩形。

- 四个数依次为左、上、右、下边界，相对于居中裁切后的参考图，左上角为 (0, 0)，右下角为 (1, 1)。只选取中心点落在矩形内的 32 × 32 网格，含左上边界，不含右下边界。至少选中一个网格。
- 矩形共同作用于所有中间帧和尾帧参考图。首帧仍使用全图。若人物跨幅移动，选取能覆盖各个目标位置的范围，或省略此选项使用整幅图引导。
- 模型仍会生成完整画面，矩形之外也可能受影响。区域过小可能改变表情或服装细节。试片和表演报告中的 `guide_region` 会记录所选区域。像素对比和低运动统计仍针对整个画面。

## 从已有分镜读取试片输入

在项目后端使用的同一工作目录和环境中执行。以下示例选择项目 12 中数据库 ID 为 9 的分镜。请把两处 ID 换成目标记录的实际值。

```bash
python3 -m scripts.render_ltx_preview --project-id 12 --scene-id 9 \
  --output-dir storage/ltx-previews/12/9/take-01
```

命令查询项目和分镜的组合，读取 `Scene.image_path` 及对应的 `.quality.json`。两者都需在本项目目录内，图片审核状态须为 `passed`，哈希须与本次读取的图片字节一致。校验后即使用内存中的该份图片，推理前释放数据库连接。不会写回正式路径或生成正式审核报告。图片技术审核与人工批准是独立环节。

默认使用分镜的图像描述和导演规划中的景别、运镜、表演提示。可以用 `--prompt` 覆盖试片描述。试片只演示指定帧数的动作，不做对白同步。若镜头明确要求参考视频、参考音频、轨迹、Union Control 或其他引擎能力，命令会拒绝执行。此时请使用项目的正式工作流。

## 离线比较单人表演

使用 [MediaPipe Face Landmarker](https://ai.google.dev/edge/mediapipe/solutions/vision/face_landmarker) 逐帧估计头部水平转角、左右眼闭合系数和嘴角微笑系数。只在选择此工具时需要安装额外依赖和约 3.76 MB 的模型。支持能安装 MediaPipe 0.10.30 的平台，需使用同一套 FFmpeg 和 ffprobe。

```bash
python3 -m pip install -e '.[preview,performance]'
python3 -m scripts.review_ltx_performance --download
python3 -m scripts.review_ltx_performance --take storage/ltx-previews/turn-01 \
  --output storage/ltx-previews/turn-01/performance.json
```

- 对照实验先用相同参数去掉尾帧及中间帧，存入另一目录。审核时追加 `--baseline 另一目录`。两组必须使用相同模型、设备类型、首帧、分镜、提示词、尺寸、帧数和种子。两组都与带引导版本的目标图比较。
- 工具核对模型和媒体哈希，从校验过的 MP4 字节顺序解码。参考图或任意一帧检测不到人脸或检测到多张人脸时停止。请检查光照、遮挡和人物数量。不会上传图像、保存面部网格或写入正式审核目录。
- `checkpoints` 记录目标帧及相邻五帧窗口的中位数，片尾取最后五帧。误差为相对参考图的绝对差，角度单位为度。表情系数在 0 和 1 之间，数值越高代表模型检测到的动作越强，不能作为准确率或人物身份判断。
- `largest_step` 标出每个指标相邻帧变化最大的位置。`longest_low_motion` 统计缩小到 256 × 144 后，连续相邻帧的平均灰度差小于 0.5 的最长时间。静止构图和有意停顿也可能触发，请结合实际画面判断。
