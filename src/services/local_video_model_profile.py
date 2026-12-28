"""Capability profile for locally configured ComfyUI video workflows.

The product needs to distinguish orchestration quality from model quality. A
workflow can satisfy the API contract while still being unable to understand a
motion prompt. This module keeps that distinction explicit and deterministic.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


def inspect_local_video_workflow(workflow: dict[str, Any]) -> dict[str, Any]:
    """Return a provider-neutral capability profile for an API workflow."""
    nodes = workflow if isinstance(workflow, dict) else {}
    classes = sorted({
        str(node.get("class_type") or "")
        for node in nodes.values()
        if isinstance(node, dict) and node.get("class_type")
    })
    class_set = set(classes)

    if "SVD_img2vid_Conditioning" in class_set:
        return {
            "model_family": "svd_xt",
            "quality_tier": "draft_motion",
            "display_name": "Stable Video Diffusion XT",
            "prompt_conditioned_motion": False,
            "action_conditioning": False,
            "start_frame_conditioning": True,
            "end_frame_conditioning": False,
            "multi_reference_conditioning": False,
            "reference_conditioning_scope": "none",
            "arbitrary_reference_images": False,
            "native_audio": False,
            "warnings": [
                "当前工作流是 SVD-XT：能让关键帧动起来，但不会真正理解动作提示词、对白或剧情因果。",
                "要接近 Seedance，需要切换到 Wan/LTX 等提示词条件视频模型。",
            ],
            "next_upgrade": "Wan2.1-Fun 1.3B I2V 或更高规格的 Wan/LTX 视频模型",
            "classes": classes,
        }

    if {
        "WanImageToVideo", "WanFirstLastFrameToVideo", "Wan22ImageToVideoLatent",
    } & class_set:
        family = "wan2.2" if "Wan22ImageToVideoLatent" in class_set else "wan2.1"
        return {
            "model_family": family,
            "quality_tier": "prompt_conditioned_candidate",
            "display_name": family.upper() + " image-to-video",
            "prompt_conditioned_motion": True,
            "action_conditioning": True,
            "start_frame_conditioning": True,
            "end_frame_conditioning": "WanFirstLastFrameToVideo" in class_set or any(
                isinstance(node, dict) and node.get("class_type") == "ShortDramaWanEndLatent"
                and bool((node.get("inputs") or {}).get("ending")) for node in nodes.values()
            ),
            "multi_reference_conditioning": any(
                name in class_set for name in (
                    "WanReferenceVideoApi", "WanVaceToVideo", "WanPhantomSubjectToVideo",
                    "CLIPVisionEncode",
                )
            ),
            # CLIP Vision on the opening/ending images is endpoint reference
            # conditioning, not an arbitrary character-sheet asset pack.
            # Keep this distinction explicit so production preflight cannot
            # claim that every character reference is bound to the graph.
            "reference_conditioning_scope": (
                "start_end_frames"
                if "CLIPVisionEncode" in class_set
                else "none"
            ),
            "arbitrary_reference_images": any(
                name in class_set for name in (
                    "WanReferenceVideoApi", "WanVaceToVideo", "WanPhantomSubjectToVideo",
                )
            ),
            "native_audio": "WanSoundImageToVideo" in class_set,
            "warnings": [],
            "next_upgrade": None,
            "classes": classes,
        }

    if any(name.startswith("LTXV") or name.startswith("LTX") for name in class_set):
        return {
            "model_family": "ltxv",
            "quality_tier": "prompt_conditioned_candidate",
            "display_name": "LTX video",
            "prompt_conditioned_motion": True,
            "action_conditioning": True,
            "start_frame_conditioning": True,
            "end_frame_conditioning": False,
            "multi_reference_conditioning": False,
            "reference_conditioning_scope": "none",
            "arbitrary_reference_images": False,
            "native_audio": False,
            "warnings": [],
            "next_upgrade": None,
            "classes": classes,
        }

    return {
        "model_family": "unknown",
        "quality_tier": "unclassified",
        "display_name": "未分类本地视频工作流",
        "prompt_conditioned_motion": False,
        "action_conditioning": False,
        "start_frame_conditioning": bool({"LoadImage", "VAEEncode"} & class_set),
        "end_frame_conditioning": False,
        "multi_reference_conditioning": False,
        "reference_conditioning_scope": "none",
        "arbitrary_reference_images": False,
        "native_audio": False,
        "warnings": ["本地视频工作流未识别，无法证明它具备剧情动作理解能力。"],
        "next_upgrade": "配置一个经过预检的 Wan 或 LTX 图生视频工作流",
        "classes": classes,
    }


def model_files_for_workflow(workflow: dict[str, Any], root: str | Path) -> list[str]:
    """Return referenced local model names when a workflow exposes them."""
    names: list[str] = []
    for node in (workflow or {}).values():
        if not isinstance(node, dict):
            continue
        inputs = node.get("inputs") or {}
        for key in ("ckpt_name", "unet_name", "clip_name", "vae_name", "model_name"):
            value = inputs.get(key)
            if isinstance(value, str) and value and not value.startswith("{"):
                names.append(value)
    base = Path(root)
    return [str(base / name) for name in dict.fromkeys(names)]
