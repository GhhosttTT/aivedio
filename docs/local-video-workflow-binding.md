# Local video workflow binding

The local engine accepts two workflow integration modes:

1. Placeholder mode for existing custom API workflows.
2. Sidecar binding mode for standard ComfyUI API exports, including official
   Wan 2.2 workflows.

Sidecar mode is preferred for upstream workflows. It updates concrete node
inputs and keeps the downloaded graph structurally unchanged. Generate a draft:

```powershell
python -m scripts.scaffold_video_workflow_bindings configs/wan22_api.json
```

The command writes `configs/wan22_api.bindings.json`. It exits with code 2 when
prompt or image nodes are ambiguous. Review every unresolved control and set
`node_id` plus `input` manually. Do not accept an automatically discovered
binding without checking the exported API graph.

Minimum production bindings are positive and negative prompts, opening and
closing images, width, height, native frame count, every active sampler seed,
output FPS, and output filename prefix. Wan 2.2 high-noise/low-noise graphs must
bind the same seed to both sampling stages. The binding file is included in the
frozen workflow profile and sample-validation fingerprint, so changing any
binding invalidates earlier approval.

Example:

```json
{
  "version": 2,
  "model_profile": "wan_2_2",
  "bindings": {
    "positive_prompt": {"node_id": "89", "input": "text"},
    "negative_prompt": {"node_id": "72", "input": "text"},
    "reference_image": {"node_id": "97", "input": "image"},
    "end_image": {"node_id": "98", "input": "image"},
    "num_frames": {"node_id": "74", "input": "length"},
    "seed": [
      {"node_id": "81", "input": "noise_seed"},
      {"node_id": "78", "input": "noise_seed"}
    ],
    "fps": {"node_id": "114", "input": "fps"},
    "output_prefix": {"node_id": "114", "input": "filename_prefix"}
  },
  "derived_controls": [
    "quality_mode",
    "repair_action",
    "quality_pipeline",
    "spatial_plan_json"
  ]
}
```

Node IDs above are illustrative. Use IDs from the workflow exported by the
target ComfyUI installation.

Quality, repair, camera, blocking, and performance directives are compiled into
the positive and negative prompts before binding. Their JSON forms remain audit
evidence unless a custom workflow declares and implements native controls for
them. A metadata node containing `quality_pipeline_json` does not prove that the
sampler consumed it.

Placeholder mode remains supported. Only placeholders are substituted; fixed
values remain unchanged. This preserves per-stage resolution, seeds, and detail
settings in multi-stage workflows.

For example, `"length": "{num_frames}"` becomes a JSON integer, even though
the input field has a different name. `"width": 1536` remains 1536, while
`"width": "{width}"` receives the requested width. Embedded placeholders such
as `"shot-{seed}"` produce text. Substitution happens once: literal braces in
an inserted prompt remain literal.

## Timing inputs

`{num_frames}`, `{video_frames}`, and `{frame_count}` all resolve to
`ceil(duration_seconds * fps)`. `{fps}` and `{duration_seconds}` are also
available. A 5.05-second shot at 16 fps requests 81 frames. Invalid, nonfinite,
or nonpositive timing is rejected before uploading reference assets.

Some video models impose additional frame-count constraints. Adapt the frame
count with that model's workflow nodes before sampling; these aliases do not
claim to satisfy a particular model's temporal alignment. A fixed frame count
in a template stays fixed. Review the resulting duration before production.

## Reference inputs

Opening frame aliases: `{reference_image}`, `{image}`, `{start_image}`,
`{first_frame}`. Closing frame aliases: `{end_image}`, `{last_frame}`.
Previous-shot frame aliases: `{continuity_reference_image}`,
`{continuity_image}`, `{previous_last_frame}`.

LTX-style temporal keyframes use `keyframe_images` and `keyframe_indices` as
parallel arrays; `keyframe_strengths` is available when the target node accepts
per-frame weights, and `keyframe_roles` carries audit labels. A custom node may
consume `keyframe_images_json` instead.
Each JSON item contains the uploaded `path`, zero-based `frame_index`,
`strength`, and semantic `role`. Bind these controls only to a temporal
conditioning node. An ordinary reference-image list does not establish frame
timing and must not be used as a substitute.

When `GENERATION_VIDEO_MID_KEYFRAME_ENABLED=true`, the director creates one
internal anchor for a simple shot and up to
`GENERATION_VIDEO_MAX_MID_KEYFRAMES` anchors for high-action, prop-interaction,
long, or performance-heavy shots. Anchors describe distinct action phases and
are assigned strictly increasing frame indices. They are generated as a
continuity chain: opening frame -> early anchor -> late anchor -> closing
frame. Each image uses the previous accepted image as its structural reference
and retains the character-sheet references for identity. Character start/end
states, prop ownership, hand assignment, injuries, wardrobe, blocking, and
declared transition rules are compiled into the matching temporal phase.

This chaining reduces incompatible independently generated poses, but it can
also accumulate image drift. Every anchor therefore passes the normal image
candidate review, is hashed into request evidence, is compared against the
generated video at its requested timestamp, and is compared again after FPS
normalization. Configure a real keyframe-aware workflow before enabling the
feature; preflight blocks a graph that only exposes ordinary reference images.

`{reference_images_json}`, `{reference_videos_json}`, and
`{reference_audios_json}` contain JSON strings listing uploaded inputs. Count
placeholders are `{reference_image_count}`, `{reference_video_count}`, and
`{reference_audio_count}`. The consuming nodes must parse those strings.

Standard single-file loader nodes should use `{driving_video}` and
`{performance_audio}` instead. These values contain the first uploaded video or
audio filename and can be bound directly to `LoadVideo`/`LoadAudio` inputs.
Wan 2.2 Animate and motion-driven HunyuanCustom routes require a real
`driving_video` binding. HunyuanVideo-Avatar performance routes require a real
`performance_audio` binding. A JSON string stored in a metadata node does not
satisfy either contract. The binding scaffold detects one unambiguous video
loader and one unambiguous audio loader automatically; multiple loader nodes
must be assigned manually.

Preflight resolves these inputs using sample asset names to validate the node
contract. It does not generate media or establish model quality. First/last
frame control, identity retention, action following, and dialogue timing still
require actual samples on the target GPU.

## Motion direction source

The director uses the scene's original visual description as the action source.
The compiled image prompt remains available for keyframe generation and framing
analysis. This prevents a static keyframe instruction from replacing the action
in the video prompt. If the original description is empty, the director falls
back to the image prompt. Original descriptions may be Chinese; the selected
video model or custom workflow must support their language.

The selected camera movement is used consistently in both the prose and the
structured camera contract. Dialogue text is preserved in full. Long dialogue
still needs timing validation and, where necessary, scene splitting; increasing
prompt length does not increase model context or lip-sync capability.

## Editable shot specification

Each scene in `Project.script.scenes` can carry `shot_spec`. The scene API
returns it and accepts it in `PUT /api/projects/{id}/scenes/{number}` alongside
the existing visual description and visible characters. Omit it to preserve the
current specification; set it to null to clear it. Editing invalidates derived
media through the existing scene-edit path. No database migration is required.

Supported fields are purpose, emotion, duration_seconds, camera_movement,
camera_intensity, action_intensity, performance_intensity,
continuity_constraints, character_states, and continuity_assets. Intensities use low/medium/high;
performance intensity is an integer from 1 to 5. Each character state has a
character_name and optional emotion, action, start_state, and end_state. State
names must be unique and must refer to visible project characters when edited
through the API or parsed from generated scripts. A generated shot that contains
character states must declare its visible characters, and every state name must
belong to that list. Remove or update obsolete states when changing visible
roles.

`continuity_assets` records deterministic production facts that have to cross a
shot boundary. Each item has a stable `asset_id`, a `kind` (`prop`, `wardrobe`,
`injury`, `environment`, `blocking`, or `other`), `start_state`, `end_state`,
`inherits_previous`, and an optional `transition_note`. States are small maps,
for example `{"holder": "Alice", "hand": "right"}` for `prop:knife`.
The next adjacent shot may declare the same asset and its opening state. When a
shared attribute changes while `inherits_previous` is true, a transition note
is required. Use a note for intended events such as a handoff, an outfit change,
or rain soaking a coat. Use a new asset ID for a genuinely different object.

The editor accepts one `key=value` item per line for each opening and ending
state. It rejects blank or duplicate asset IDs before saving. Structured assets
are included in the director prompt and opening-frame contract, so they travel
with the same plan as camera and character direction.

The director consumes these explicit values, carries the specification in its
serialized plan, appends continuity locks and performance direction to the video
prompt, and carries end states into the end-frame prompt. A specified duration
must fit the configured workflow capacity; measured speech can lengthen the
shot within that capacity. The reviewer receives the same specification.
The script generator accepts a single-line JSON `镜头规格` field; older text
templates contribute their story beat and emotion when this field is absent.

This is the shared direction contract's first implementation. The script
workbench provides a dedicated editor and read-only summary for these fields.
It validates the duration and performance ranges before saving, removes blank
continuity lines, and excludes states for roles that are no longer visible.
Reference asset binding and generation parameters still use the existing
production contracts. State transitions are instructions, not a physical
simulation or proof that a model follows them. Deterministic cross-shot
state-transition validation remains further work.

Production readiness performs a conservative adjacent-shot state audit. It
reports an explicit left/right hand flip between one shot's end state and the
next shot's start state when neither state declares a handoff. It also compares
matching structured asset attributes across adjacent shots and reports an
undeclared change. These are review warnings, not proof of a visible mismatch;
free-form movement and non-adjacent scenes are intentionally not inferred.

## Frozen continuity asset pack

When a project uses `continuity_assets`, freeze the approved project snapshot
with `POST /api/projects/{project_id}/freeze-continuity-assets`. The manifest
is stored under the project continuity directory and includes every scene's
asset state, a per-scene hash, and a project signature. Image and video tasks
use the approved opening or ending asset states as generation directives.

Changing a scene's visual description or its asset state invalidates the pack.
Generation then stops before submitting a new provider job until the pack is
frozen again. Projects that do not declare any structured continuity assets
remain compatible and report this gate as `not_configured`.

The workbench's **连续性资产锁** section freezes this pack alongside the
spatial plan and visual style. A stale pack appears as a production repair
action. This contract establishes state provenance; model output still needs
frame review because a frozen prompt does not prove visual compliance.

## Reference-image identity scoring

`POST /api/projects/{project_id}/characters/{character_id}/identity-score-image`
uses the configured local llama.cpp VLM to inspect one already registered
character reference image. The VLM returns canonical observations for facial
geometry, eyes, eyebrows, nose, mouth, jawline, hair, skin tone, distinctive
mark, and wardrobe; those observations are then scored against the frozen
identity specification. The endpoint accepts only a reference path already
registered for that character, so it cannot be used to read arbitrary local
files. A VLM score remains review evidence and needs calibration against real
approved cast references before it becomes a commercial-quality acceptance
threshold.

Keyframe compilation consumes a separate opening-frame contract containing
emotion, each character's start state, and continuity locks. End states and
motion instructions are excluded from this input so the compiler does not draw
the completed action in the starting image. The image reviewer receives this
opening-frame contract as well. The complete specification participates in the
compiled-prompt cache key and story-review fingerprint; changing the plan
requires recompilation and renewed story approval even if the visual sentence
has not changed. This binds the input contract, while real image inspection is
still required to establish that visible constraints were followed.

## LTX-2.5 Motion Track

Use the [Lightricks Motion Track workflow](https://github.com/Lightricks/ComfyUI-LTXVideo/blob/master/example_workflows/2.5/LTX-2.5_ICLoRA_Motion_Track_Distilled.json)
with a local LTX-2.5 transformer and the motion-track IC-LoRA listed in the
[model instructions](https://github.com/Lightricks/ComfyUI-LTXVideo/blob/master/example_workflows/2.5/README.md).
Keep image conditioning enabled. Export the expanded API graph from ComfyUI.
Use local text encoders and check the prompt inputs and image scaling on this
export. Set the resize node to the same short edge as the generation canvas.

```sh
python -m scripts.scaffold_video_workflow_bindings configs/ltx_tracks.json
```

Review the generated sidecar. In particular, bind `motion_tracks_json` directly
to `LTXVDrawTracks.tracks`. Binding to the interactive editor can leave saved
editor points in control. The [draw node](https://github.com/Lightricks/ComfyUI-LTXVideo/blob/master/sparse_tracks.py)
expects one pixel coordinate per frame per track, encoded as a JSON string.
The service expands normalized coordinates and times with linear interpolation.
Repeating a position at two different times produces a hold. The first point
is at time 0 and the last at 1. Each shot accepts 1–8 tracks of 2–32 points.

Add this entry to the existing `engines` array in the registry named by
`COMFYUI_VIDEO_ENGINE_REGISTRY_PATH`. Paths are relative to the registry.

```json
{
  "id": "ltx-tracks",
  "model_profile": "ltx_2_5_motion_tracks",
  "workflow_path": "ltx_tracks.json",
  "bindings_path": "ltx_tracks.bindings.json",
  "capabilities": {"identity_reference": true, "motion_control": true, "motion_tracks": true}
}
```

An example `shot_spec` for a stationary first half followed by a rightward move

```json
{
  "shot_role": "action",
  "duration_seconds": 2,
  "motion_tracks": [{"points": [
    {"t": 0, "x": 0.2, "y": 0.5},
    {"t": 0.5, "x": 0.2, "y": 0.5},
    {"t": 1, "x": 0.7, "y": 0.5}
  ]}]
}
```

Select `local_comfyui`, use a multiple of 64 on each axis and set
`GENERATION_VIDEO_MODEL_FPS` to at least 24. Set `GENERATION_VIDEO_MAX_FRAMES`
to cover the target duration rounded up to the nearest 8k + 1 frame grid.
At 24 fps, 2 seconds needs 49 frames and 5 seconds needs 121 frames.
The [ref0.5 weights](https://huggingface.co/Lightricks/LTX-2.3-22b-IC-LoRA-Motion-Track-Control)
need a downscale factor of two on the 32x latent. Connect the second output of
`LTXICLoRALoaderModelOnly` to `LTXAddVideoICLoRAGuide.latent_downscale_factor`.
Use 960×576 or 576×960 for example. Leave `COMFYUI_VIDEO_OUTPUT_NODE` empty for automatic selection when a single
sampled result and a tracks preview are saved.

This specialist needs the approved opening frame. Use separate shots for
driving video, performance audio, multi-character acting or temporal anchors.
Keep general-purpose engines registered for untracked shots. A successful
preflight checks wiring only. Run a real clip and review the result before
approving the worker.

### 在 GPU 机器上验证轨迹样片

在分镜列表里点击编辑，展开「镜头规格」下的「运动轨迹」。从首帧上纹理清楚的位置拖向终点，可插入拐点或停留，调整到达时间，再拖动预览时间检查每个位置。只修改轨迹时保留首帧和配音。整集制作会跳过已标注的首帧，生成前还会核对保存轨迹时的图片摘要。要修改画面描述或重画首帧，请先清空轨迹，待新首帧生成后重新绘制。

先把上面的引擎条目加入本机注册表。下面是一组示例配置，适合在单独的 GPU 验证环境里使用。实际显存、模型文件和引擎路径以所在机器为准。

```dotenv
GENERATION_PROVIDER=local_comfyui
COMFYUI_VIDEO_ENGINE_REGISTRY_PATH=configs/video-engines.json
GENERATION_WIDTH=768
GENERATION_HEIGHT=1344
GENERATION_VIDEO_MODEL_FPS=24
GENERATION_VIDEO_MAX_FRAMES=145
GENERATION_REQUIRE_VIDEO_REVIEW=true
GENERATION_VIDEO_POSTPROCESS=true
```

准备一张相同比例、含单个人物的首帧，另存为 `opening.png`。复制
[`examples/ltx-motion-shot.json`](../examples/ltx-motion-shot.json) 并把首点移到人物身上。下例的预期动作是先停半秒，再向画面右侧移动。描述和点位要与这张图一致。

```sh
python -m scripts.validate_local_generation render-motion-sample \
  --engine-id ltx-tracks --first-frame opening.png \
  --shot-spec examples/ltx-motion-shot.json \
  --description "单人侧身，先停留半秒，然后平稳向右移动，机位固定" \
  --output storage/validation
```

这条命令会占用 GPU，依赖已配置的本地 ComfyUI 和视频审核服务。
每个引擎在输出目录有独立的 `motion-shot-*` 目录，保留输入规格、工作流预检、
候选片和最终 `clip.mp4`，重复运行前先归档原目录。查看
`clip.quality.json` 中的 `final_video_review.technical_metrics.motion_track_adherence`
可检查每条轨迹的平均误差、90 分位误差、终点误差和存活特征数。
样片运行只验证选定引擎，完整验收仍要运行生产预检、基准对比、人工审核和 `summarize`。

光流在长边最多 640 像素的分析画面上跟踪局部纹理。最大位移不足 4 个分析像素、
存活特征不足 3 个或明显遮挡时，无法可靠验证动作。镜头整体平移也可能产生
相似位移，因此请结合首帧匹配、角色审核和人工看片判断表演效果。

## LTX-2.5 Union Control

在「分镜 → 编辑 → 镜头规格 → 参考视频控制」选择模式，点击「上传参考视频」，预览后保存。单个文件上限为 256 MiB，支持 MP4、MOV、MKV、WebM 和 M4V。使用本地 ComfyUI，先审核首帧，再生成独立的单人动作镜头或空镜。手绘轨迹、表演音频、多人表演和时序关键帧需要另设镜头。

选用与目标画幅一致、主体完整可见的素材。系统只读取开头与镜头等长的画面，居中裁切，去掉原声。画面时长不足时，请换一段更长的参考视频。文件只能在上传它的项目内选用。

| 工作台选项 | 适合的镜头 | 接入引导分支的节点 | 注册表中的 `model_profile` |
| --- | --- | --- | --- |
| 姿态 | 全身走动、转身 | `DWPreprocessor`，开启 `detect_body` | `ltx_2_5_union_pose` |
| 深度 | 主体从远处走近 | `VideoDepthAnythingProcess` → `VideoDepthAnythingOutput` | `ltx_2_5_union_depth` |
| 轮廓 | 形状清晰的物体移动 | `CannyEdgePreprocessor` | `ltx_2_5_union_canny` |

### 连接并注册工作流

1. 在 ComfyUI 中打开 [Lightricks 官方 Union Control 工作流](https://github.com/Lightricks/ComfyUI-LTXVideo/blob/master/example_workflows/2.5/LTX-2.5_ICLoRA_Union_Control_Distilled.json)。按[模型清单](https://github.com/Lightricks/ComfyUI-LTXVideo/blob/master/example_workflows/2.5/README.md)安装 LTX-2.5 主模型、[Union Control ref0.5 权重](https://huggingface.co/Lightricks/LTX-2.3-22b-IC-LoRA-Union-Control)和对应的预处理节点。启用首帧输入，使用本地文本编码器。
2. 从 `LoadVideo` 连接到 `GetVideoComponents`，将图像帧送入表中的一条分支，按画布调整尺寸后送到 `LTXAddVideoICLoRAGuide.image`。引导从第 0 帧开始。将 `LTXICLoRALoaderModelOnly` 的第二个输出连接到引导节点的 `latent_downscale_factor`。保留首轮采样后的 `LTXVCropGuides`，保存去除引导帧后的成片。每种模式分别导出展开的 API 工作流。
3. 以姿态为例，保存为 `configs/ltx-pose.json`，再生成绑定文件。

```sh
python -m scripts.scaffold_video_workflow_bindings configs/ltx-pose.json
```

复核 `configs/ltx-pose.bindings.json`。将 `driving_video` 直接绑定到 [`LoadVideo.file`](https://github.com/Comfy-Org/ComfyUI/blob/master/comfy_extras/nodes_video.py)，开场图片单独绑定。确保正负提示词、每轮采样的种子、画布尺寸、视频与音频潜变量的帧数以及输出帧率都使用本次镜头的设置。若保存多个视频，核对 `COMFYUI_VIDEO_OUTPUT_NODE` 指向成片。

将下面的条目加入 `configs/video-engines.json` 的 `engines` 数组。路径相对于注册表目录。表中的其他模式使用各自的 ID、工作流和绑定文件。普通镜头要保留通用引擎。缺少匹配模式或实际接线不符时，受控镜头会停止生成。

```json
{
  "id": "ltx-pose",
  "model_profile": "ltx_2_5_union_pose",
  "workflow_path": "ltx-pose.json",
  "bindings_path": "ltx-pose.bindings.json",
  "capabilities": {"identity_reference": true, "motion_control": true}
}
```

### 单人姿态审核

姿态模式在提交 GPU 渲染前先检测引导视频。每台运行工作流预检和视频任务的机器需要安装项目依赖及 [OpenMMLab RTMO-S](https://github.com/open-mmlab/mmpose/tree/main/projects/rtmo)。首次运行下面的安装命令会从 OpenMMLab 下载归档并校验归档与模型的 SHA-256。可以用 `--archive /path/to/rtmo.zip` 指定提前下载的[同一版本](https://download.openmmlab.com/mmpose/v1/projects/rtmo/onnx_sdk/rtmo-s_8xb32-600e_body7-640x640-dac2bf74_20231211.zip)。默认安装到 `models/pose/rtmo-s.onnx`，可在环境变量 `GENERATION_VIDEO_POSE_MODEL_PATH` 设置其他路径。

```sh
python -m scripts.setup_pose_review
python -m scripts.setup_pose_review --check
```

审核使用本地 CPU。可先用两段等长、恒定帧率的 MP4 离线检查。命令返回码 0 表示姿态通过，1 表示动作不匹配，2 表示输入或模型不可用。

```sh
python -m scripts.setup_pose_review --compare walk.mp4 candidate.mp4
```

分析器按时间对齐最多 32 个采样点，在每帧以髋部为中心、躯干长度为单位比较肘、腕、膝和踝。人物大小和画面平移对结果影响较小。它保留动作方向与时间，要求有效采样覆盖至少 75%，动作相似度至少 0.55，关节位置平均误差不超过 0.35 个躯干长度，90 分位误差不超过 0.70。这些是项目启发式阈值。只移动镜头、静态站姿、多人表演和遮挡严重的画面不适合该模式。空镜请使用深度或轮廓。

生成后的候选和交付视频分别检查。通过光流检查的姿态镜头仍需通过关节审核。在最终报告的 `final_video_review.technical_metrics.driving_motion_reference.pose` 查看结果。旧版只记录光流的姿态样片需重新验证。深度、轮廓及手绘轨迹无需姿态模型。

### 验证一条参考视频

在单独的 GPU 验证环境使用以下示例。宽高都取 64 的倍数，原生帧率至少为 24。模型帧数须符合 8k + 1 的要求，2 秒、24 fps 的镜头会准备 49 帧，额外帧使用末帧补齐。动作评分只比较分镜内的画面，成片按输出帧率裁到最接近目标时长的完整帧。例如，2.1 秒的镜头在 24 fps 下需要 57 个模型输入帧，交付 50 帧。若转为 30 fps 则交付 63 帧。

```dotenv
GENERATION_PROVIDER=local_comfyui
COMFYUI_VIDEO_ENGINE_REGISTRY_PATH=configs/video-engines.json
GENERATION_WIDTH=960
GENERATION_HEIGHT=576
GENERATION_VIDEO_MODEL_FPS=24
GENERATION_VIDEO_OUTPUT_FPS=24
GENERATION_VIDEO_TARGET_SECONDS=2
GENERATION_VIDEO_MAX_FRAMES=145
GENERATION_REQUIRE_VIDEO_REVIEW=true
GENERATION_VIDEO_POSTPROCESS=true
```

启动 ComfyUI 和视频审核服务。在仓库根目录准备一张与画布同宽高比的 `opening.png`，以及至少两秒的 `walk.mp4`。命令行示例允许使用本机路径，[样例规格](../examples/ltx-union-shot.json)里的相对路径以运行命令的目录为准。

```sh
python -m scripts.validate_local_generation render-motion-sample \
  --engine-id ltx-pose --first-frame opening.png \
  --shot-spec examples/ltx-union-shot.json \
  --description "固定机位，单人向画面右侧行走" \
  --output storage/validation
```

通过接线预检后会实际调用 GPU。查看 `storage/validation/motion-shot-*/` 中的 `clip.mp4` 和 `clip.quality.json`。在 `final_video_review.technical_metrics.driving_motion_reference` 中检查动作节奏和方向。保留参考原片及转换后的引导视频，后续审核会复查文件摘要。再次运行前归档旧目录或更换输出目录。

光流只能估计画面运动。遮挡、弱纹理、相机平移都可能干扰判断。请结合视频审核和人工回放，核对人物身份、关节动作、背景稳定性和实际节奏。
