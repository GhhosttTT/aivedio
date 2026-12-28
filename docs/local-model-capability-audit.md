# 本机生成模型能力审计

审计日期：2026-12-26  
审计范围：仓库配置、实际 ComfyUI 实例、`ComfyUI/models`、自定义节点、turnaround 相关实现。  
约束：本次只读审计，不下载模型，不修改核心生成逻辑，不把 workflow 模板或 Python 包误判为已安装模型。

## 1. 结论

| 能力 | 本机状态 | 结论 |
| --- | --- | --- |
| SDXL/写实图片生成 | 已具备 | 可运行。存在 Juggernaut XL、RealVisXL、SDXL base 等 checkpoint，项目已有对应 workflow。 |
| IPAdapter/FaceID 身份保持 | 已具备 | 可运行。存在 SDXL FaceID Plus V2、对应 LoRA、InsightFace `buffalo_l` 和 CLIP Vision；项目 workflow 使用 `IPAdapterUnifiedLoaderFaceID`/`IPAdapterFaceID`。 |
| SAM/局部修复基础组件 | 部分具备 | SAM 权重和 CLIPSeg 模型存在，Impact Pack/CLIPSEG 节点存在；但当前 image-repair workflow 之前已经出现过 CLIPSeg 运行时维度错误，不能直接视为生产可用。 |
| 姿态/OpenPose/DWPose | 不具备 | 未发现姿态估计权重或姿态 ControlNet 权重；`controlnet` 目录只有占位文件。 |
| 深度/Depth ControlNet | 不具备 | 未发现 Depth Anything、MiDaS、ZoeDepth 或 SDXL depth ControlNet 权重；只能看到 Python 包/模板痕迹，不能作为 ComfyUI 可用模型。 |
| 通用 ControlNet | 不具备 | 没有可加载的 ControlNet checkpoint，现有 workflow 也没有 ControlNet 节点链路。 |
| Qwen Image Edit | 不具备 | 仓库有 GGUF workflow 模板，但本机没有 `Qwen_Image_Edit-Q3_K_M.gguf`、Qwen Image CLIP、Qwen Image VAE，也没有证据表明对应 ComfyUI 节点已安装。 |
| Wan 视频 | 已具备基础链路 | Wan 2.1 Fun 1.3B、Wan 2.2 TI2V 5B、UMT5、VAE 和视频 workflow 文件存在；当前更适合低分辨率/短片段验收，不能据此等同 Seedance 质量。 |

## 2. 实际运行环境证据

ComfyUI 实际路径为：

`F:\study\aishortmovie\aivedio\ComfyUI`

通过 `GET http://127.0.0.1:8188/system_stats` 读取到：

- ComfyUI `0.20.1`
- Python `3.12.7`
- PyTorch `2.11.0+cu126`
- GPU `NVIDIA GeForce RTX 3060`
- VRAM 总量约 `12.88 GB`
- 启动参数包含 `--lowvram`

这证明 ComfyUI 服务本身真实存在并能响应，不代表每个仓库 workflow 都能执行。

## 3. 已存在的模型与节点

### 3.1 图片与身份保持

在 `ComfyUI/models/checkpoints` 发现：

- `Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors`，约 7.1 GB
- `RealVisXL_V5.0_fp16.safetensors`，约 6.9 GB
- `sd_xl_base_1.0.safetensors`，约 6.9 GB
- 另有 SD 1.5、Pony、SVD、LTXV checkpoint

在 `ComfyUI/models/ipadapter` 发现：

- `ip-adapter-faceid-plusv2_sdxl.bin`，约 1.49 GB
- `ip-adapter-faceid-plusv2_sd15.bin`，约 157 MB

在 `ComfyUI/models/loras` 发现 SDXL/SD15 FaceID Plus V2 LoRA。  
在 `ComfyUI/models/insightface/buffalo_l` 发现 `w600k_r50.onnx`、检测器和关键点模型。  
在 `ComfyUI/models/clip_vision` 发现 CLIP ViT-H、bigG 和 `clip_vision_h.safetensors`。

仓库的 `configs/comfyui_workflow_ipadapter_sdxl.json` 明确使用：

- `IPAdapterUnifiedLoaderFaceID`
- `IPAdapterFaceID`
- SDXL checkpoint

这条链路和磁盘上的模型是匹配的。自定义节点目录也存在 `ComfyUI_IPAdapter_plus`。

### 3.2 SAM/CLIPSeg

发现：

- `ComfyUI/models/sams/sam_vit_b_01ec64.pth`
- `ComfyUI/models/clip/clipseg-rd64-refined/model.safetensors`
- `ComfyUI-CLIPSEG`
- `ComfyUI-Impact-Pack`

仓库的 `configs/comfyui_workflow_sdxl_production_reference_12gb.json` 和 `configs/comfyui_workflow_image_repair.json` 使用 `CLIPSegDetectorProvider`、`SAMLoader`、`FaceDetailer`。这说明修复组件有文件和节点基础，但当前不应直接打开生产开关：此前实际运行中过 `CLIPSeg().segment_image` 的维度解包错误，仍需要单独修复并验收。

### 3.3 视频

发现：

- `ComfyUI/models/diffusion_models/wan2.1_fun_inp_1.3B_bf16.safetensors`
- `ComfyUI/models/diffusion_models/wan2.2_ti2v_5B_fp16.safetensors`
- `ComfyUI/models/text_encoders/umt5_xxl_fp16.safetensors`
- `ComfyUI/models/text_encoders/umt5_xxl_fp8_e4m3fn_scaled.safetensors`
- `ComfyUI/models/vae/wan_2.1_vae.safetensors`
- `ComfyUI/models/vae/wan2.2_vae.safetensors`
- `ComfyUI/models/clip_vision/clip_vision_h.safetensors`

仓库的 `configs/comfyui_workflow_wan21_i2v.json` 存在，`.env` 当前指向该 workflow。Wan 2.2 相关模型虽在磁盘上，但仓库当前配置并未证明已经有可直接执行的 Wan 2.2 workflow 绑定，因此不能把它当成已完成的 2.2 生产链路。

## 4. 明确缺失的能力

### 4.1 ControlNet/姿态/深度

`ComfyUI/models/controlnet` 只有 `put_controlnets_and_t2i_here` 占位文件，没有 checkpoint。  
在实际模型目录中未发现以下类型的权重：

- OpenPose、DWPose、RTMPose、姿态估计 ONNX
- SDXL OpenPose ControlNet
- SDXL Depth ControlNet
- MiDaS、ZoeDepth、Depth Anything 可直接用于本链路的权重

因此当前 turnaround 只能依赖文字提示和 IPAdapter 的视觉相似性，不能用姿态图、深度图或 ControlNet 锁定头部转角、身体朝向和空间构图。

### 4.2 Qwen Image Edit

`configs/comfyui_workflow_qwen_image_edit_gguf_12gb.json` 只是模板，引用了：

- `Qwen_Image_Edit-Q3_K_M.gguf`
- `qwen_2.5_vl_7b_instruct-Q4_K_M.gguf`
- `qwen_image_vae.safetensors`
- `UnetLoaderGGUF`
- `CLIPLoaderGGUF`
- `TextEncodeQwenImageEditPlus`

实际 `ComfyUI/models` 未发现上述 Qwen Image Edit 权重。模板存在不能证明 Qwen Image Edit 已部署；当前不应让生产 readiness 因此误判为通过。

## 5. turnaround workflow 可改造性判断

### 5.1 当前实现做了什么

`src/services/character_reference_auto.py` 会按 front、three-quarter、side、back 等视图生成候选，使用 IPAdapter 权重和视图提示词，然后走图像质量/身份/turnaround 特征审核。front 视图还会复用已经审核过的 identity master。

这套设计对于“候选生成 + 自动拒绝明显错误”是合理的，尤其适合现有 SDXL + FaceID 模型。

### 5.2 当前实现不能保证什么

仓库里没有独立的 pose/depth/ControlNet turnaround workflow。现有 SDXL workflow 的核心节点是 KSampler + IPAdapter，并没有姿态/深度控制分支。  
因此提示词中的 `strict three-quarter view`、`side view` 等只是软约束，不能保证几何角度。当前已经观察到 three-quarter 候选接近正脸、质量门拒绝的结果，这与模型能力边界一致，不是单纯把提示词再写长就能解决的问题。

结论：

- 可以合理改造成“IPAdapter 候选生成器”，继续用于探索和人工挑选。
- 不能在没有姿态/深度控制模型前，把它改名或标记为“生产级严格 turnaround workflow”。
- 不能通过复制 front 图片到多个视图来清除生产阻塞；那会伪造多角度资产并破坏连续性审计。

## 6. 可执行建议

### 立即可做，不下载模型

1. 保持当前 IPAdapter + FaceID 身份主图链路，继续将 turnaround 质量门设为硬门；失败就阻断，不自动冻结。
2. 将 turnaround 明确分成两种模式：`identity_reference_candidate` 和 `production_turnaround`。前者允许候选探索，后者必须拥有真实的五视图/八视图资产以及角度特征审核。
3. 对现有 SDXL workflow 做一次只读 preflight：确认 checkpoint、FaceID、InsightFace、CLIP Vision 和自定义节点全部被 ComfyUI API 暴露；不要只检查 JSON 文件存在。
4. 单独修复并验收 CLIPSeg/SAM image-repair workflow。该问题与 turnaround 不是同一条链路，不应混在一起放行。
5. Wan 2.1 继续用于短镜头验收；Wan 2.2 只有在存在实际 API workflow、节点绑定和单镜头验收证据后才切换。

### 后续需要补齐的能力

1. 姿态控制：补齐与 SDXL checkpoint 匹配的 OpenPose/DWPose 预处理和 ControlNet 权重，并增加“输入参考图 -> 姿态图 -> 生成”的验收样例。
2. 深度控制：补齐深度估计模型和 SDXL depth ControlNet，用于固定人物在场景中的空间位置和镜头构图。
3. Qwen Image Edit：只有在确认 ComfyUI-GGUF/对应节点和三类权重都在本机后，才把 Qwen 路由从模板状态提升为可用状态。
4. 如果暂时不补模型，产品应诚实采用“正面身份主图 + 软提示词 + VLM 拒绝不合格候选”的降级方案，并把 `missing_character_turnaround_album` 保留为生产阻塞。

## 7. 最终判定

本机不是“没有生成能力”：SDXL、IPAdapter/FaceID、SAM/CLIPSeg 基础组件和 Wan 视频模型都已存在，ComfyUI 服务也能响应。  
但本机目前没有能把 turnaround 变成可靠多角度资产的硬控制能力，也没有 Qwen Image Edit 的实际模型文件。要达到企业级生产链路，当前最重要的不是继续堆提示词，而是补齐姿态/深度控制并对修复 workflow 做真实验收；在此之前，生产 readiness 阻断是正确行为。
