# RTX 3060 12GB 短剧生成：实现与验收

本轮基于 GitHub `d4dbc26` 梳理。目标设备由用户提供：RTX 3060，12GB 显存。
开发电脑只检测到 Intel UHD 630，没有连接目标 GPU 主机。代码测试、媒体处理测试和模型质量测试应分别记录，不能相互替代。

## 1. 已确认的生成问题

| 原路径的问题 | 本轮处理 |
| --- | --- |
| 剧本模板要求章节和大段描写，解析器依赖不同标题 | 模板统一为解析器支持的格式；保留中文原始画面描述 |
| 翻译提示词强制人像、完美皮肤、85mm，再经过增强器和优化器扩写 | 单次关键帧编译；保留空镜、景别和动画风格；限制描述长度，拒绝多时刻动作 |
| 配置 Juggernaut 后自动切回 SDXL 基础模型加 LCM LoRA；参数混用 | 保持选定工作流，关闭隐式提示词/参数优化 |
| IP-Adapter 模板实际使用 SD 1.5 | 增加 SDXL 参考图模板，要求参考图与文生图使用相同 checkpoint |
| 按 JSON 节点顺序猜测正负提示词节点 | 沿采样器的 conditioning 连接定位 |
| 将本机绝对路径直接交给 ComfyUI | 通过 `/upload/image` 上传并使用服务器返回的名称 |
| 把说话人当作画面人物；自动将第一张图保存为角色参考 | 优先使用剧本的出现角色；参考图需明确选择 |
| 模型失败时默认输出占位图、静帧和静音 | 默认关闭草稿兜底；草稿不允许通过生产审核 |
| instruct 模型用原始 completion 接口，缺少对话模板 | 使用 llama.cpp chat completion；检测输出截断和上下文不足 |

这些问题足以导致效果下降。修复后仍需评估模型自身的构图、人体、多人物交互能力。

## 2. 当前流程

```text
故事与短分镜生成
  -> 独立审核请求：因果、动机、连续性、可拍摄性
  -> 不合格时最多定向修订一次，再次审核
  -> 审核通过后保存剧本和稳定英文角色特征
  -> 生产前复核当前分镜（手动修改会使旧审核失效）
  -> 批量编译短提示词，保存缓存，再卸载本地语言模型
  -> 每个分镜串行生成多张关键帧候选，技术评分 + 本地 VLM 评分，择优晋级
  -> 卸载 ComfyUI 模型，串行生成多个图生视频候选
  -> 卸载 SVD，使用本地视觉语言模型抽帧评分：画面质量、身份漂移、动作连续性、闪烁变形
  -> 选择抽帧评分最高的视频候选晋级
  -> 所有镜头通过后才允许合成
```

一张关键帧优先包含一个人物、一个主要动作、一个地点和一种主光源。
对话可用正反打，递物可拆为道具特写与接收者反应，复杂动作应在剧本层分镜。
编译器发现必须跨多个时刻的动作时会要求重新拆镜头，不会直接截掉句子后声称已保留情节。
75 个英文单词是工程上的描述长度上限，并非 CLIP token 上限，也不保证模型理解了全部语义。
多人同框时，系统会把剧本中该镜头的所有可见角色身份锚点一起写入提示词，并要求保持角色彼此区分。
如果角色有结构化身份档案，系统还会生成 pairwise 身份对比合同，例如“Alice must not look like Bob”，把不同脸型、眼睛、鼻子、服装等差异压缩进关键帧提示词和视频导演提示词，专门压制同脸、混脸和服装互换。
单人镜头仍优先使用该角色参考图；多人镜头暂时不把单个 FaceID 参考图强行套到整张图，避免一张脸污染所有人。
构图约束由代码强制拼接进最终提示词：单人镜头限制“唯一可见人物、脸无遮挡”，双人镜头固定“角色 A 在画面左侧、角色 B 在画面右侧”，多人镜头按左、中、右等位置分配。
镜头复杂度诊断会记录人物数、连续动作、运镜、动作数量和描述长度；默认追加“单帧冻结、单主动作、静态机位”的约束并写入生成报告。若设置 `GENERATION_BLOCK_COMPLEX_SHOTS=true`，需要拆分的镜头会在生成前阻断。
复杂多人互动后续仍需要 OpenPose、Depth、区域提示或专用视频模型来稳定姿态和空间关系。

## 3. 3060 起步配置

视频模型应使用显式的12GB注册表合同。先复制
`configs/local_video_engine_registry.12gb.example.json`，替换为本机真实的 ComfyUI API
workflow 和 bindings 文件，再配置：

```env
LOCAL_VIDEO_VRAM_BUDGET_GB=12
COMFYUI_VIDEO_ENGINE_REGISTRY_PATH=./configs/local_video_engine_registry.json
GENERATION_WIDTH=544
GENERATION_HEIGHT=960
GENERATION_VIDEO_TARGET_SECONDS=3.0
GENERATION_VIDEO_MODEL_FPS=24
GENERATION_VIDEO_MAX_FRAMES=72
CELERY_WORKER_CONCURRENCY=1
```

这组参数以3秒原生24fps镜头为单位，单镜头72帧。先在480P/540P级别生成并筛选，最终
再补帧和超分。注册表中超过12GB最低显存的14B全精度工作流会被路由器过滤，避免在渲染
阶段才发生OOM。示例中的FP8和CPU offload只是工作流合同；ComfyUI图本身仍必须实际加载
对应量化权重并启用卸载节点。

本机已实测的低显存预览路线是 `ltxv-2b-0.9.8-distilled.safetensors`：它能在 RTX 3060
12GB 上生成提示词驱动的视频，但目前只登记为 `ltxv_2b_preview`，不能通过正式生产门槛。
使用它时必须把 LTXV 的帧数按 `8n+1` 绑定，并使用 25fps；否则 ComfyUI 会静默把 16 帧
截成 9 帧。它适合验证轻微运镜和动作提示词，不能替代多关键帧、身份锁定或表演驱动模型。
路由器只把它登记为 `motion_control`，不会把输入图误报成 `identity_reference`；对白、情绪
特写和需要保持演员脸部的镜头会被挡在正式生产链之外。

本机也已实测 `wan2.1_fun_inp_1.3B_bf16.safetensors` 的 Wan I2V 路线。为了适配 12GB
显存，默认使用 FP8 权重加载、`320x576` 原生画布、8 步、25fps、单任务串行；后处理会
放大到 `768x1344` 并严格补齐到目标时长。一次 3.6 秒样片已生成 89 帧，经过后处理为
90 帧/3.6 秒，人物从正面转向窗边的身份和动作比 LTXV 更稳定。没有明确末帧时，运行时
会把 `WanFirstLastFrameToVideo` 自动切换成 `WanImageToVideo`，避免首镜头尾部雾化淡出。
该路线仍是本地候选预览，不宣称具备 Seedance 的口型、表演驱动或多关键帧能力。

默认制图图已升级为串行生产链：

1. SDXL基础构图采样，确定角色、机位、光线和主体关系。
2. 潜空间放大1.35倍，保留构图后增加可用细节像素。
3. 低去噪二次采样，修复材质、服装和背景层次。
4. CLIPSeg + SAM人脸/眼睛局部修复。
5. 独立CLIPSeg + SAM手部/手指局部修复，使用更低去噪避免改坏道具。
6. 角色参考图版本让FaceID模型贯穿上述两次采样和两次局部修复。

这两张图依赖本机存在以下ComfyUI节点和模型：

- `CheckpointLoaderSimple`使用的Juggernaut XL v9权重。
- 角色版使用的`IPAdapterUnifiedLoaderFaceID`和`IPAdapterFaceID`节点及FaceID资产。
- `FaceDetailer`、`CLIPSegDetectorProvider`、`SAMLoader`节点。
- `sam_vit_b_01ec64.pth`。

应用会通过ComfyUI `/object_info`核对节点，并检查checkpoint、UNet、VAE、ControlNet、
IP-Adapter、视觉编码器和SAM等模型输入。缺少节点或权重时会在提交生成任务前失败。

先使用一套验证过的 SDXL checkpoint 跑通 6 个镜头，避免同时更换模型、LoRA、采样器和镜头设计。
当前默认 Juggernaut 面向写实画面。动画需要选择匹配风格的 SDXL checkpoint；流程支持保留动画提示词，默认模型不承诺适合所有画风。

```dotenv
GENERATION_PROVIDER=local_comfyui
GENERATION_QUALITY_PROFILE=seed_dance_reference
COMFYUI_DEFAULT_WORKFLOW_TYPE=juggernaut
COMFYUI_WORKFLOW_PATH=./configs/comfyui_workflow_sdxl_production_12gb.json
COMFYUI_REFERENCE_WORKFLOW_PATH=./configs/comfyui_workflow_sdxl_production_reference_12gb.json
COMFYUI_VRAM_MODE=lowvram
COMFYUI_VIDEO_WORKFLOW_PATH=
GENERATION_WIDTH=768
GENERATION_HEIGHT=1344
GENERATION_STEPS=28
GENERATION_CFG=6.0
GENERATION_IMAGE_CANDIDATES=5
GENERATION_IMAGE_REFINEMENT_PASSES=2
GENERATION_IMAGE_MIN_SCORE=4.0
GENERATION_IMAGE_PLATFORM_MIN_SCORE=4.1
GENERATION_IMAGE_AESTHETIC_FEATURE_MIN_SCORE=4.0
GENERATION_TURNAROUND_FEATURE_MIN_SCORE=4.0
GENERATION_REQUIRE_IMAGE_REVIEW=true
GENERATION_IMAGE_POSTPROCESS_COMMAND=python C:/models/facefix/refine.py --input {input} --output {output} --prompt {prompt} --negative {negative_prompt} --reference {reference}
GENERATION_REQUIRE_IMAGE_POSTPROCESS=true
GENERATION_IMAGE_POSTPROCESS_TIMEOUT_SECONDS=1800
GENERATION_BLOCK_COMPLEX_SHOTS=true
GENERATION_VIDEO_CANDIDATES=4
GENERATION_VIDEO_REFINEMENT_PASSES=2
GENERATION_VIDEO_MIN_SCORE=4.0
GENERATION_VIDEO_PLATFORM_MIN_SCORE=4.1
GENERATION_VIDEO_AESTHETIC_FEATURE_MIN_SCORE=4.0
GENERATION_REQUIRE_VIDEO_REVIEW=true
ENABLE_DRAFT_MEDIA_FALLBACK=false
CELERY_WORKER_CONCURRENCY=1
LLM_N_CTX=8192
LOCAL_REVIEW_BACKEND=llama_cpp
LOCAL_REVIEW_BASE_URL=http://127.0.0.1:8080/v1
LOCAL_REVIEW_MODEL=local-vlm
LOCAL_REVIEW_TIMEOUT=300
```

这是质量优先的起步参数，会明显增加每个镜头耗时，不是 12GB 显存占用保证。`GENERATION_QUALITY_PROFILE=seed_dance_reference` 会把图片有效候选数从 5 放大到最多 10、视频有效候选数从 4 放大到最多 8，并额外增加精修轮次。显存或排队时间扛不住时，优先把质量档位降到 `hongguo_reference`，再把候选数降到 3，最后再降分辨率。当前 SVD 后端仍以横屏输入为主；竖屏视频和复杂运动需要单独验收。
文本模型可沿用已可运行的 GGUF。显存紧张时先降低文本模型 GPU 层数或使用较小量化模型，避免与图像模型同时驻留。
`llama-cpp-python` 已从过旧的固定版本调整为 `>=0.3.16,<0.4`，目标机器需安装与驱动匹配的 CUDA 构建，不能只确认 Python 包安装成功。

只启动一个消费 GPU 任务的 worker。Windows 使用：

```powershell
python -m celery -A src.tasks.celery_app worker --pool=solo --concurrency=1 --loglevel=info --queues=default,image,video,audio,localization
```

多 worker 或 API 中同时启动其他模型任务仍可能抢占显存；本轮没有实现跨主机的全局 GPU 调度器。专用 3060 环境应一次运行一个生产任务，并与源片译制错峰执行。

参考图需有可识别主体。FaceID 对插画和高度风格化人物可能失败，不能把失败当作保持身份成功。
可使用匹配模型的 `IPAdapterAdvanced` 工作流；当前图适配器支持简单 `KSampler + CLIPTextEncode` 图，不承诺任意 ComfyUI 导出图均可直接接入。
更改 checkpoint 时，文生图和参考图模板必须一起修改。

## 4. 用时间换图像质量

当前关键帧生成已经改为候选择优：

```text
角色定妆
  -> 多张正面参考图候选
  -> 技术评分 + llama.cpp VLM 评分
  -> 最佳图保存为角色参考图，候选和 reference_quality.json 保留

同一分镜提示词
  -> candidate_01 / candidate_02 / candidate_03 ...
  -> 每张记录 seed、steps、cfg、尺寸
  -> 基础技术评分：曝光、边缘清晰度、色彩丰富度、尺寸合法性
  -> 若本地 VLM 可用，再评分：剧情匹配、构图、美观、画面完整性、身份一致性
  -> 低分候选的问题证据写入下一轮提示词与负面提示词
  -> 分数最高且达到门槛的候选复制为正式 scene image
  -> 保存 .quality.json 和 .generation.json
```

`GENERATION_QUALITY_PROFILE` 控制时间换质量的预算档位和视觉合约。`seed_dance_reference` 会在 `GENERATION_IMAGE_CANDIDATES` 和 `GENERATION_VIDEO_CANDIDATES` 的基础上放大候选数并增加精修轮次，同时把自然肤质、稳定脸型、真实服装、受控实景光、商业色彩和反 AI 光泽/塑料感的要求写入图片提示词、负向提示词、视频审核 payload 和 VLM rubric；`hongguo_reference` 保持配置值，适合先跑通流程或显存紧张时使用。
`GENERATION_IMAGE_CANDIDATES` 是每轮候选起点。质量优先建议从 5 开始；在 `seed_dance_reference` 下有效图片候选数会放大到 10，但仍受 `GENERATION_MAX_IMAGE_CANDIDATES` 限制。3060 12GB 扛不住时降到 3。
`GENERATION_IMAGE_REFINEMENT_PASSES` 是额外精修轮数。设为 2 表示最多生成三轮候选；第一轮已经有 VLM 高分图时会提前停止。
`GENERATION_IMAGE_MIN_SCORE` 是晋级门槛。建议先用 4.0，人工校准后再提高。
`GENERATION_IMAGE_PLATFORM_MIN_SCORE` 是图片短剧平台观感门槛，会对商业美观、构图、画面完整性、脸部身份和整体身份加权；平均分够但塑料感、廉价滤镜、脏光或平台观感差的候选不会晋级。
`GENERATION_IMAGE_AESTHETIC_FEATURE_MIN_SCORE` 是平台美学子项门槛。VLM 返回 `platform_aesthetic_scores` 时，系统会分别检查肤质、灯光、色彩、手机可读性、背景分离、制作质感和修复痕迹；任一关键项低分会拉低候选平台分，避免“总分看起来够但画面廉价”的图被选中。
同一个图片子项门槛也用于关键帧 `platform_reference_scores`。VLM 需要返回 `seed_dance_gap`、`premium_casting`、`mobile_frame_value`、`production_design` 和 `viewer_scroll_stop_appeal`；系统会写入图片候选的 `platform_reference_gate`，并在 `GENERATION_REQUIRE_IMAGE_REVIEW=true` 时要求这组评分存在且通过。失败候选会进入关键帧返修队列，把 Seed Dance 差距、演员质感、手机画面价值、制作设计和首帧停留吸引力写入下一轮生成约束。
`GENERATION_TURNAROUND_FEATURE_MIN_SCORE` 是角色三视图立体画册的五官/轮廓门槛。正面会检查脸型、眼睛、鼻子、嘴、发型、独特标记、体型和正面服装；侧面会检查 90 度侧脸、鼻梁剪影、发型轮廓、体型和侧面服装；背面会检查背面角度、发型后轮廓、服装背影和不能露正脸。
`GENERATION_IMAGE_POSTPROCESS_COMMAND` 是入选关键帧后的本地精修命令，可接 FaceDetailer、CodeFormer/GFPGAN、高清化、超分或 ComfyUI 二段工作流。示例命令只是占位，需要替换为目标机器实际存在的脚本、ComfyUI API 包装器或批处理命令。命令支持 `{input}`、`{output}`、`{prompt}`、`{negative_prompt}`、`{reference}` 占位符。开启 `GENERATION_REQUIRE_IMAGE_POSTPROCESS=true` 后，精修命令未配置、失败、未产出图像或输出与输入完全一致都会阻断该镜头，避免“生产 profile 写了 face_repair/upscale，但实际没有跑精修”。生产就绪检查也会阻断 `GENERATION_REQUIRE_IMAGE_POSTPROCESS=false` 或命令为空的配置。
`GENERATION_REQUIRE_IMAGE_REVIEW=true` 时，本地 VLM 不可用会直接拦截图片，不会只靠技术指标放行。开发调试可以临时设为 false；最终生产就绪检查会把 false 作为 blocker，不允许声称达到生产视觉质量。
`GENERATION_QUALITY_PROMPT_APPEND` 会追加到每张候选图的正向提示词，用来稳定构图、人体和主动作可读性。
`GENERATION_QUALITY_NEGATIVE_APPEND` 会追加到负向提示词，用来压制截断、脏光、畸形手脸、随机文字和水印。

当第一轮低于门槛时，系统会提取低分项证据和 major/critical 问题，例如“脸被裁掉”“手指断裂”“灯光脏”，并写入下一轮候选图的修正提示词。这一层能把等待时间转化成可解释的迭代，而不是只盲目换 seed。

这个机制提升的是命中率和可追溯性，仍依赖底层模型、checkpoint、LoRA、Control/IPAdapter 节点质量。低质模型生成 20 张也可能只能选出较差的一张；候选择优不能替代更强模型或人工定妆。

视频阶段同样支持候选择优。`GENERATION_VIDEO_CANDIDATES` 会让同一关键帧串行生成多个视频候选，并轻微扰动运动强度和噪声增强参数；在 `seed_dance_reference` 下有效视频候选数会放大到 8，但仍受 `GENERATION_MAX_VIDEO_CANDIDATES` 限制。每个候选都会保存独立的 `.review.json` 抽帧审核报告，最终视频旁边保存 `.quality.json` 候选排序。若第一轮候选都低于门槛，`GENERATION_VIDEO_REFINEMENT_PASSES` 会追加稳定性优先的精修轮，自动降低运动强度和噪声，优先压制身份漂移、闪烁和动作断裂。最终生产必须设置 `GENERATION_REQUIRE_VIDEO_REVIEW=true`，避免 llama.cpp 视觉模型离线时把未审核视频当成高质量结果；生产就绪检查会阻断 false。

视频候选选择除了平均分，还会单独检查身份和时间稳定性。`GENERATION_VIDEO_IDENTITY_MIN_SCORE=4.0` 要求 `facial_identity` 和 `identity_consistency` 都达到 4 分；`GENERATION_VIDEO_TEMPORAL_MIN_SCORE=4.0` 要求 `temporal_consistency` 达到 4 分。若一个候选平均分更高但脸漂或同脸，它会排在身份稳定候选之后；若正式审核开启且所有候选身份/时间门槛都失败，任务会进入失败并写入返修队列。
视频还会计算 `GENERATION_VIDEO_PLATFORM_MIN_SCORE`，把剧情匹配、构图、商业美观、画面完整性、脸部身份、整体身份和时间连续性合成短剧平台分。这个分数用于拦截“技术上可用但不像红果/短剧平台成片”的候选，例如塑料皮肤、廉价滤镜、脏光、随机文字/水印、修复痕迹或手机屏幕上表情不可读。
`GENERATION_VIDEO_AESTHETIC_FEATURE_MIN_SCORE` 是视频平台美学子项门槛。VLM 返回 `video_aesthetic_scores` 时，系统会检查肤质稳定、灯光一致、色彩一致、手机可读性、动作顺滑、背景稳定和无闪烁修复痕迹；低分子项会拉低视频候选平台分。
同一个视频子项门槛也用于视频 `platform_reference_scores`。VLM 需要返回 `seed_dance_gap`、`premium_casting`、`mobile_frame_value`、`production_design` 和 `viewer_scroll_stop_appeal`，系统会把它写入视频 `platform_reference_gate`；单镜头候选、最终归一化视频和整片合成审核都会要求该门槛通过，避免“基础分合格但明显不像高质短剧平台成片”的视频进入发布链路。
当这些平台参考项失败并进入 `refine_video_commercial_aesthetic` 返修时，系统会提高视频候选数和精修轮数，并把 Seed Dance 差距、首秒停留、演员质感、手机画面价值、制作设计写入下一轮视频生成与 workflow 能力提示。

若配置 `COMFYUI_VIDEO_WORKFLOW_PATH`，视频阶段会改用本地 ComfyUI 图生视频 API workflow，适合接入 Wan、AnimateDiff、VideoHelperSuite 或其他本地视频节点。工作流 JSON 可使用 `{prompt}`、`{negative_prompt}`、`{reference_image}`、`{width}`、`{height}`、`{duration_seconds}`、`{fps}`、`{seed}`、`{output_prefix}`、`{motion_bucket_id}`、`{noise_aug_strength}` 占位符；执行时系统会上传当前关键帧并替换这些值。低分精修轮会把 motion/noise 下调，因此工作流应把这两个占位符接到对应的视频采样节点。

生产级视频 workflow 还必须真实消费空间合同：`{spatial_plan_json}`（景别、机位、轴线、人物站位）、`{spatial_control_references_json}`（pose/depth/camera 控制提示）以及 `{spatial_asset_pack_json}` 或 `{spatial_scene_contract_hash}`（冻结包绑定）。这些值应连接到实际的控制节点、条件节点或 prompt 编译节点；仅把它们写入无效的 metadata 不会通过生产 profile/preflight。系统会把同一合同写入 provider request、生成证据和交付 manifest。留空时继续使用内置 SVD 服务，但生产 readiness 会阻断该路径，避免把草稿 fallback 当成 Seedance 级成片。
关键帧 image workflow 也必须声明并消费同一组 `{spatial_plan_json}`、`{spatial_control_references_json}` 和 `{spatial_asset_pack_json}`/`{spatial_scene_contract_hash}` 占位符。`POST /api/projects/workflow-profile/freeze` 会同时校验 image 与 video workflow；图片阶段如果只把空间合同写进报告而没有接到控制节点或 prompt 编译节点，profile 会拒绝冻结，避免首帧先于视频阶段发生构图漂移。

## 5. 审核与抽帧评分

情节审核：检查全部分镜编号，必须每个编号恰好出现一次。独立 critic 请求可使用同一本地文本模型，属于第二次审稿，不等同于独立模型的交叉验证。

关键帧审核：每个候选图保存独立评分。基础技术评分可以离线运行，本地 VLM 评分需要 `llama-server` 的 OpenAI 兼容接口可用。
图片 VLM 评分包含剧情匹配、构图、美观、画面完整性、脸部身份、整体身份一致性。`facial_identity` 会单独比较脸型、眼睛、鼻子、嘴、发型、年龄感和角色独特特征；多人镜头会把每个可见角色的 name/appearance 作为结构化证据送入审核，避免只凭提示词里一段长文本判断。若 VLM 返回 `platform_aesthetic_scores`，系统还会单独记录肤质、灯光、色彩、手机可读性、背景分离、制作质感、修复痕迹这些短剧平台观感维度。若 VLM 返回图片 `platform_reference_scores`，系统会单独记录 Seed Dance 差距、演员/角色质感、手机画面价值、制作设计和首帧停留吸引力；生产图片审核开启后，缺少这组评分或任一关键项低分都会阻断关键帧晋级。
整部片子的视觉风格也需要冻结：调用 `POST /api/projects/{project_id}/freeze-visual-style`，保存项目级风格画册，包括统一色彩、光线、肤质、商业短剧质感、场景装饰一致性和负向风格漂移约束。后续关键帧和视频导演提示词都会引用这份资产包；若主题、分镜视觉描述、地点或时间段变化，生产就绪检查会要求重新冻结。
角色定妆应先做三视图立体画册：可调用 `POST /api/projects/{project_id}/characters/{character_id}/generate-turnaround-album` 为正面、侧面、背面分别生成多张候选并择优；也可手工准备三张参考图后调用 `POST /api/projects/{project_id}/characters/{character_id}/freeze-turnaround-album`。系统会保存每个视图的路径、hash 和控制提示，用来锁定脸部、发型轮廓、身体比例、服装正侧背细节。生成三视图时，本地 VLM 若返回 `turnaround_feature_scores`，系统会按视角和五官/轮廓维度写入 `turnaround_gate`；正式环境开启 `GENERATION_REQUIRE_IMAGE_REVIEW=true` 后，未通过这些维度会阻断三视图生成。任一视图或身份档案变化后，生产就绪检查会要求重新冻结。
生产前应先冻结角色定妆包：先生成或上传角色参考图，再生成身份方案，最后调用 `POST /api/projects/{project_id}/characters/{character_id}/freeze-asset-pack`。冻结包会保存身份档案 hash、参考图路径和参考图 hash。后续只要修改身份方案或替换参考图，生产就绪检查会要求重新冻结，避免未审批的新脸进入成片生成。
角色定妆包冻结前，项目内可见角色的 `distinctiveness_report` 必须通过；如果两个角色五官和服装过像，系统会拒绝冻结，要求重做其中一个角色身份方案。
角色定妆后还应冻结项目空间计划：调用 `POST /api/projects/{project_id}/freeze-spatial-plan`，把每个分镜的景别、机位、轴线、人物站位、道具焦点和 pose/depth/camera 控制提示写入 `spatial_asset_pack.json`。如果分镜、对白、可见角色或空间计划变化，生产就绪检查会要求重新冻结，避免前后镜头站位和机位漂移。
本机 ComfyUI 工作流也需要冻结：配置 `COMFYUI_WORKFLOW_PATH`、`COMFYUI_REFERENCE_WORKFLOW_PATH`、`COMFYUI_VIDEO_WORKFLOW_PATH` 后调用 `POST /api/projects/workflow-profile/freeze`。生产 profile 会记录 image/reference/video workflow 路径、文件 hash、能力声明和质量阈值。`reference` workflow 用于角色定妆、三视图立体画册、IP-Adapter/FaceID 参考控制，缺失时生产 profile 无法冻结。后续如果 workflow 文件被替换，或缺少 identity、spatial control、pose/depth、first-last-frame video、motion control、face repair、upscale、candidate review 等能力，生产就绪检查会阻断最终生成。
生产 profile 也会冻结平台观感门槛、平台美学/平台参考子项门槛、三视图五官门槛和图片后处理命令 hash。调整 `GENERATION_IMAGE_PLATFORM_MIN_SCORE`、`GENERATION_IMAGE_AESTHETIC_FEATURE_MIN_SCORE`、`GENERATION_TURNAROUND_FEATURE_MIN_SCORE`、`GENERATION_VIDEO_PLATFORM_MIN_SCORE`、`GENERATION_VIDEO_AESTHETIC_FEATURE_MIN_SCORE`、`GENERATION_IMAGE_POSTPROCESS_COMMAND` 或 `GENERATION_REQUIRE_IMAGE_POSTPROCESS` 后，需要重新冻结 workflow profile。
评分报告位于正式图片同目录，后缀为 `.quality.json`。候选图保留为 `.candidate_01.png` 等，便于人工回看和调参。

画面评分：每镜头至少 3 帧，长镜头约每秒一帧；采样覆盖时长的 5% 至 95%。超过 59 秒的片段要求拆分，避免静默截断审核范围。
每批最多 3 个采样帧，可另附 1 张参考图。按剧情匹配、构图、可见瑕疵、脸部身份、整体身份一致性、时间连续性分别给 0 至 5 分，并写明证据。
视频 `facial_identity` 会在抽帧之间比较脸型、五官、发型和角色外貌锚点，专门暴露脸在运动中变人、同脸化或五官漂移的问题。
时间连续性会检查同一人物的脸、发型、服装、体型和相对站位是否稳定，动作推进是否合理，是否出现闪烁、变形、突然多出或消失的人，以及无关镜头跳变。
若 VLM 返回 `video_aesthetic_scores`，系统会单独记录肤质稳定、光色稳定、手机可读性、动作顺滑、背景稳定和修复痕迹这些成片观感维度，避免单帧看起来尚可但连续视频廉价或闪烁的候选晋级。
若 VLM 返回视频 `platform_reference_scores`，系统会单独记录 Seed Dance 差距、演员/角色质感、手机画面价值、制作设计和首秒停留吸引力。这个门槛在单镜头 `.quality.json`、最终归一化视频和 `.composition_review.json` 中都会被检查，失败时会进入视频商业美学返修队列。
基础 VLM 决策门槛为平均分至少 4、各项至少 3、无 major/critical 问题。生产候选选择在此基础上加严：图片候选的 `facial_identity` 和 `identity_consistency` 默认必须达到 4 分；视频候选的 `facial_identity`、`identity_consistency` 和 `temporal_consistency` 默认必须达到 4 分。任一批失败，整个镜头不能通过。
文件损坏、模型离线、JSON 无效、漏审或重复帧号会记录 `error`，不会生成默认高分。

报告保存于 `storage/projects/<项目ID>/reviews/`：

- `story_attempt_0.json`、`story_attempt_1.json`：情节审核与修订轨迹。
- `story.json`：最新生成阶段审核。
- `production_story.json`：当前数据库分镜的生产前审核。
- `shot_complexity.json`：生产前镜头复杂度诊断，列出需要拆分或警告的分镜。
- `scene_<ID>.json`：采样时间、图片路径、文件哈希、分项评分和问题。
- `generation.json`：整个项目的画面审核结果。

`GET /api/projects/<ID>/generation-review` 可读取本人项目的报告，并返回 `summary`，直接标出 stale 报告、复杂镜头数量和下一步动作。当前前端还没有独立的评分工作台。
合成前会重新核对剧情与媒体哈希，改动后的素材需要重新审核。
现有数据库状态没有新增 `needs_review` 枚举：审核未通过的任务状态为失败，原因及报告中明确记录需要复核。

这些分数属于视觉语言模型判断，尚未与人工标注校准。时间连续性审核会拦截采样帧中可见的身份漂移、闪烁和帧间运动异常；抽帧仍可能漏掉两帧之间的瞬时问题，不能据此宣称电影级质量或全面时序审核完成。
当前评分对象是分镜视频，合成后的字幕、音画同步和总片节奏还需成片验收。

## 6. 可直接运行的验证

先安装并启动 ComfyUI、本地文本模型、llama.cpp 视觉模型，确保 FFmpeg 与 ffprobe 可执行。
视觉审核服务使用 llama.cpp 的 OpenAI 兼容 `/v1/chat/completions` 接口。示例：

```powershell
llama-server -m .\models\vlm\model.gguf --mmproj .\models\vlm\mmproj.gguf --host 127.0.0.1 --port 8080 -c 8192 -ngl 99
```

也可以使用支持 `-hf` 自动加载多模态投影的 GGUF 仓库。关键是模型必须支持图像输入；普通文本 GGUF 不能做画面审核。
安装模型和节点后执行以下命令；预检失败会返回非零退出码并保存具体原因。

```powershell
python -m scripts.validate_local_generation preflight
python -m scripts.validate_local_generation preflight-video-workflow --video-workflow ".\configs\comfyui_video_workflow.json"
python -m scripts.validate_local_generation render-images
python -m scripts.validate_local_generation review-images
python -m scripts.validate_local_generation review-video --video "path/to/scene.mp4" --description "女孩在办公室门口拿着红色信封"
python -m scripts.validate_local_generation compare-baseline --candidate "path/to/scene.mp4" --baseline "path/to/seed-dance-reference.mp4"
python -m scripts.validate_local_generation summarize
python -m scripts.validate_local_generation acceptance-package
```

可通过 `--base-url http://GPU主机地址:8188` 连接同一局域网的 ComfyUI。
固定用例为 `examples/local_generation_cases.json`；可用 `--cases` 指向自己的镜头集。
输出默认保存于 `storage/validation`。`preflight-video-workflow` 会检查视频 workflow 文件、占位符、可能的视频输出节点和 ComfyUI 节点/模型可用性；通过后仍需要真实跑片确认运动质量。`render-images` 没有占位回退，成功也只标记为待本地 VLM 与人工检查，不能等同于质量达标。
默认用例已包含 `scene`、`visible_characters` 和 `reference_requirements`。如果自定义 `--cases`，也应为每个角色镜头写入这些字段；需要逐角色或逐视角参考图时，可在单个 case 上加入 `reference_image`，`review-images` 会沿用该参考图做本地 VLM 审核。
人工复核可先运行 `python -m scripts.validate_local_generation manual-review-template` 生成模板，再补全为 `storage/validation/manual_review.json`。最小格式示例：`{"cases":[{"id":"discovery","score":4.5,"decision":"accept","dimension_scores":{"identity_match":4.2,"character_distinctiveness":4.1,"phone_readability":4.2,"platform_aesthetic":4.1,"visual_integrity":4.2,"story_match":4.3},"note":"角色身份和道具都稳定"}],"clip":{"score":4.3,"decision":"accept","candidate_video":"path/to/scene.mp4","seed_dance_contact_sheet":"storage/validation/seed_dance_contact_sheet.png","watched_full_clip":true,"watched_seed_dance_contact_sheet":true,"dimension_scores":{"identity_stability":{"score":4.2,"evidence":"主角脸型发型服装在全片稳定"},"temporal_motion":{"score":4.1,"evidence":"动作连续且没有明显闪烁变形"},"acting_performance":{"score":4.0,"evidence":"眼神和反应能读出对白情绪"},"commercial_aesthetic":{"score":4.1,"evidence":"灯光肤质色彩接近商业短剧质感"},"seed_dance_gap":{"score":4.0,"evidence":"与对照图的主要差距较小"},"composition_continuity":{"score":4.2,"evidence":"构图裁切和镜头方向保持连续"}},"note":"完整成片和对比图已复核，整体接近候选标准"}}`。`manual_review.json` 必须覆盖 `render.json` 中的每个 case id，并且必须包含候选视频、Seed Dance contact sheet、完整成片复核、逐项 clip 证据；本地 `candidate_video` 和 `seed_dance_contact_sheet` 路径必须实际存在，远程 URL 可作为外部证据。不能只挑好看的关键帧评分。`summarize` 会汇总预检、渲染、图片 VLM 审核、视频抽帧审核、Seed Dance 基准对比和人工评分，生成 `validation_summary.json`。只有环境、workflow、关键帧图片审核、关键帧平台参考门槛、视频审核、视频身份/时间/美感门槛、基准对比、Seed Dance contact sheet 证据、逐 case 人工评分、完整成片人工复核都通过，并且所有 `repair_queue` 返修动作已清空时，才会标记为 `ready_for_seed_dance_candidate`。
如果人工复核的 `issue_tags`、`issues` 或 `blocking_issues` 写入 `identity drift`、`flicker`、`bad anatomy`、`watermark`、`身份漂移`、`闪烁` 等阻断问题，即使分数达到 4，也不能进入候选状态；应先返修再重新复核。
`acceptance-package` 会在 `storage/validation` 生成 `acceptance_package.json` 和 `acceptance_package.md`，把预检、渲染 case、人工评分缺口、视频身份/时间门槛、Seed Dance 基准对比、调参建议、质量分数卡和返修队列合成一份人工验收包。真实 GPU 跑片后应优先看这份 Markdown：它会列出每个样片必须检查的角色身份、服装、构图、五官、动作连续性、闪烁变形、随机文字/水印和整体美观问题。
`validation_summary.json` 还会生成 `calibration_recommendations` 和 `quality_scorecard`：身份漂移会建议重做角色参考或加严参考权重，闪烁/动作断裂会建议降低运动强度和增加视频精修轮，构图/裁切会建议拆镜头或加 Control/Depth/Pose 约束。`quality_scorecard.production_score` 是 0-5 的综合质量信号；`quality_scorecard.next_focus` 会指出当前最弱维度和建议动作，例如 `platform_aesthetic -> refine_prompt_composition`。分数卡状态不是 `clean` 时，应先按 `next_focus` 返修并重新跑 `quality-loop`、`summarize` 和 `acceptance-package`。
项目生产就绪检查会读取 `storage/validation/validation_summary.json`。如果该文件缺失或状态不是 `ready_for_seed_dance_candidate`，前端“生产就绪”面板会显示样片验证阻断，并提供“运行真实 GPU 样片验证”动作提示。这个阻断用于防止只凭单元测试、接口测试或未人工验收的样片宣称达到短剧成片质量。`image_platform_reference_gate_passed` 必须为 true；否则会提示 `sample_validation_image_platform_reference_gate_not_passed`，要求先修复关键帧 Seed Dance 差距、演员质感、手机画面价值、制作设计和首帧停留吸引力。`quality_scorecard.status` 必须为 `clean`；否则会提示 `sample_validation_quality_scorecard_needs_repair`，并显示下一步应该优先返修的维度和动作。
生成审核报告中的 `repair_queue` 会区分三类动作：`auto` 可直接重跑关键帧或视频，`setup_required` 需要先重做三视图、身份档案、空间冻结、workflow profile 或启动本地 VLM，`manual` 需要人工判断后再选择返工动作。
命令行单独执行视觉审核前，应先结束其他 GPU 作业并卸载其模型。

## 7. 下一步验收顺序

1. 在真实 3060 上运行预检，记录驱动、模型完整名称、节点版本、显存峰值和每镜头耗时。
2. 固定 checkpoint、分辨率、种子，对比旧提示词与新提示词。至少覆盖空镜、单人中景、反应特写、道具特写、正反打和目标动画风格。
3. 人工选择角色定妆图，连续测试同一角色至少 6 镜头，检查脸、发型、服装、道具和位置连续性。
4. 收集至少 30 个好坏样本，人工评分后校准关键帧 VLM 门槛，统计误放行和误拦截。先做到可解释、可复核，再提高候选数和精修轮数。
5. 跑一条真实配音的 20 至 30 秒短剧，检查每个镜头时长与对白匹配、字幕不抢画面、画风统一、抽帧证据完整。
6. 再扩展复杂互动、局部重绘、姿态/构图控制、竖屏图生视频和更长剧情。明确区分步骤问题、模型上限和显存约束。

满足上述实图和成片验收前，项目仍处于待 GPU 联调阶段。

## 8. 实现依据

- [ComfyUI 本地接口](https://docs.comfy.org/development/comfyui-server/comms_routes)：参考图上传、节点信息、队列及模型卸载。
- [llama-cpp-python 对话调用](https://llama-cpp-python.readthedocs.io/en/latest/#chat-completion)：使用 GGUF 的对话模板。
- [llama.cpp 多模态文档](https://raw.githubusercontent.com/ggml-org/llama.cpp/master/docs/multimodal.md)：`llama-server` 支持图片输入和 OpenAI-compatible `/chat/completions`。
- [llama-cpp-python OpenAI 兼容服务](https://llama-cpp-python.readthedocs.io/en/latest/)：可作为本地 OpenAI API 替代，并提供 Vision API 支持。

## Windows 低内存模式下的 Wan 2.2

当前 5B 工作流使用预先转换的 FP8 权重。首次部署请在项目根目录用带 PyTorch 和 safetensors 的 Python 执行以下命令。先停止推理任务，预留 5 GB 以上磁盘空间。转换按张量读取原文件，保留原件，目标已存在时停止。

```powershell
python scripts/prepare_wan_fp8.py ComfyUI/models/diffusion_models/wan2.2_ti2v_5B_fp16.safetensors ComfyUI/models/diffusion_models/wan2.2_ti2v_5B_fp8_local.safetensors
./scripts/start_comfyui_windows.ps1
```

低显存启动方式使用原生显存分配并关闭异步卸载、锁页内存。若出现 Windows 1455，请查看任务管理器的内存「已提交」和正在加载的模型。分开运行视觉审核和视频生成，等任务完成并释放模型后再切换。原 FP16 权重仍可在单独的工作流中使用。
