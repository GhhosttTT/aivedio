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
