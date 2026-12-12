"""Time-indexed first-frame tracks for LTX-2.5 Motion Track IC-LoRA."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

from src.models.shot_specification import MotionTrack

PROFILE = "ltx_2_5_motion_tracks"
CONTROL = "motion_tracks_json"


def plan_tracks(plan: dict | None) -> list:
    spec = plan.get("shot_spec") if isinstance(plan, dict) else None
    return (spec.get("motion_tracks") or []) if isinstance(spec, dict) else []


def scene_tracks(scene) -> list:
    return plan_tracks({"shot_spec": getattr(scene, "shot_spec", None)})


def require_scene_opening(scene):
    """Verify the exact image that was present when the artist saved the path."""
    if not scene_tracks(scene):
        return
    path = getattr(scene, "image_path", None)
    if not path or not Path(path).is_file():
        raise ValueError("运动轨迹缺少首帧，请重新生成首帧并确认轨迹")
    script = getattr(getattr(scene, "project", None), "script", None)
    if not isinstance(script, str):
        return
    item = next((item for item in json.loads(script).get("scenes", [])
                 if isinstance(item, dict) and item.get("scene_number") == scene.scene_number), {})
    expected = item.get("motion_track_opening_sha256")
    if expected:
        from src.services.generation_review import file_hash
        if file_hash(Path(path)) != expected:
            raise ValueError("运动轨迹的首帧已改变，请核对新图并重新绘制轨迹")


def require_track_canvas(width: int, height: int):
    # The official ref0.5 IC-LoRA halves the 32x VAE latent on both axes.
    if min(width, height) < 64 or width % 64 or height % 64:
        raise ValueError("LTX ref0.5 画布宽高必须为 64 的倍数")


def track_frame_count(duration: float, fps: int, limit: int) -> int:
    if fps < 24 or not math.isfinite(duration) or duration <= 0:
        raise ValueError("LTX IC-LoRA shots require at least 24 native fps and a positive duration")
    frames = max(9, 8 * math.ceil((duration * fps - 1) / 8) + 1)
    if frames > min(10000, limit):
        raise ValueError(f"LTX IC-LoRA shot requires {frames} frames, above the configured native frame budget")
    return frames


def sample_tracks(tracks: list, frames: int, width: int, height: int) -> list[list[dict]]:
    """Piecewise linear timing avoids spline overshoot and preserves intentional holds."""
    if not 1 <= len(tracks) <= 8 or not 2 <= frames <= 10000 or min(width, height) < 2:
        raise ValueError("Invalid motion track count, frame count or dimensions")
    result = []
    for track in tracks:
        points = MotionTrack.model_validate(track).points
        path = []
        segment = 0
        for index in range(frames):
            t = index / (frames - 1)
            while points[segment + 1].t < t:
                segment += 1
            a, b = points[segment:segment + 2]
            alpha = (t - a.t) / (b.t - a.t)
            path.append({
                "x": round((a.x + (b.x - a.x) * alpha) * (width - 1), 3),
                "y": round((a.y + (b.y - a.y) * alpha) * (height - 1), 3),
            })
        if len({(p["x"], p["y"]) for p in path}) == 1:
            raise ValueError("Motion track has no movement at the rendered frame rate")
        result.append(path)
    return result


def track_payload(tracks, frames, width, height):
    return json.dumps(sample_tracks(tracks, frames, width, height), separators=(",", ":"))


def track_signature(tracks, frames, width, height):
    raw = track_payload(tracks, frames, width, height)
    return {"sha256": hashlib.sha256(raw.encode()).hexdigest(), "frame_count": frames,
            "width": width, "height": height, "track_count": len(tracks)}


def has_track_graph(graph: dict) -> bool:
    return isinstance(graph, dict) and any(isinstance(n, dict) and n.get("class_type") == "LTXVDrawTracks" for n in graph.values())


def weight_name(graph, key, port):
    value = (graph[key].get("inputs") or {}).get(port)
    if isinstance(value, list) and len(value) == 2 and value[1] == 0:
        node = graph.get(str(value[0]), {})
        if node.get("class_type") in {"PrimitiveString", "PrimitiveStringMultiline"}:
            value = node.get("inputs", {}).get("value")
    return value.lower().replace("_", "-") if isinstance(value, str) else ""


def tracked_output(graph: dict, requested_output: str = "", *, opening: str | None = None, controls=None) -> str:
    draws = [i for i, n in graph.items() if n.get("class_type") == "LTXVDrawTracks"]
    if len(draws) != 1:
        raise ValueError("Expected exactly one LTXVDrawTracks node")
    return conditioned_output(graph, requested_output, opening=opening, weights="motion-track-control-ref0.5",
                              draw=draws[0], controls=controls)


def conditioned_output(graph: dict, requested_output: str, *, opening: str | None, weights: str,
                       guide: str | None = None, draw: str | None = None, controls=None) -> str:
    """Follow the conditioned video latent through sampling, optional refinement and decoding."""
    def kind(node_id):
        return graph.get(node_id, {}).get("class_type")

    def inputs(node_id):
        return graph[node_id].get("inputs") or {}

    def parent(key, name, slot=0):
        link = inputs(key).get(name) if key in graph else None
        if (isinstance(link, list) and len(link) == 2 and type(link[1]) is int
                and link[1] == slot and str(link[0]) in graph):
            return str(link[0])
        return None

    def enabled(node_id, name):
        value = inputs(node_id).get(name, 1)
        if isinstance(value, list):
            value = graph.get(parent(node_id, name), {}).get("inputs", {}).get("value")
        return isinstance(value, (int, float)) and value > 0

    def boolean(value, seen=frozenset()):
        if type(value) is bool:
            return value
        if not isinstance(value, list) or len(value) != 2 or value[1] != 0:
            return None
        key = str(value[0])
        if key in seen or kind(key) not in {"PrimitiveBoolean", "ComfyNotNode"}:
            return None
        resolved = boolean(inputs(key).get("value"), seen | {key})
        return not resolved if kind(key) == "ComfyNotNode" and resolved is not None else resolved

    def prompt_value(i, port):
        # Follow the official local encoder, including the prompt-enhancement
        # and API switches. An unknown or cyclic switch is not evidence.
        value = inputs(i).get(port)
        seen = set()
        while isinstance(value, list) and len(value) == 2:
            key, slot = str(value[0]), value[1]
            if key in seen or key not in graph or slot not in (0, 1):
                return None
            seen.add(key)
            node = inputs(key)
            if kind(key) == "LTXVConditioning":
                if slot != int(port == "negative"):
                    return None
                value = node.get(port)
            elif slot != 0:
                return None
            elif kind(key) == "ComfySwitchNode":
                switch = parent(key, "switch")
                selected = boolean(node.get("switch"))
                if kind(switch) == "StringContains" and inputs(switch).get("string") == "":
                    selected = False
                if selected is None:
                    return None
                value = node.get("on_true" if selected else "on_false")
            elif kind(key) in {"PrimitiveString", "PrimitiveStringMultiline", "CLIPTextEncode", "TextGenerateLTX2Prompt"}:
                field = {"CLIPTextEncode": "text", "TextGenerateLTX2Prompt": "prompt"}.get(kind(key), "value")
                value = node.get(field)
            else:
                return None
        return value

    def active_image(i):
        if kind(i) != "LTXVImgToVideoInplace" or not enabled(i, "strength"):
            return False
        if boolean(inputs(i).get("bypass", False)) is not False:
            return False
        source = parent(i, "image")
        transforms = {"ResizeImageMaskNode": "input", "ImageScale": "image", "ImageScaleBy": "image",
                      "LTXVPreprocess": "image", "Reroute": "input"}
        seen = set()
        while kind(source) in transforms and source not in seen:
            seen.add(source)
            source = parent(source, transforms[kind(source)])
        return kind(source) == "LoadImage" and (opening is None or inputs(source).get("image") == opening)

    def sampler(key, loader, condition, latent, slot):
        if kind(key) not in {"SamplerCustomAdvanced", "SamplerCustom", "KSampler", "KSamplerAdvanced"}:
            return False
        owner = parent(key, "guider") if kind(key) == "SamplerCustomAdvanced" else key
        if owner != key and kind(owner) not in {"CFGGuider", "BasicGuider"}:
            return False
        positive = "conditioning" if kind(owner) == "BasicGuider" else "positive"
        if parent(owner, "model") != loader or parent(owner, positive) != condition:
            return False
        if positive == "positive" and parent(owner, "negative", 1) != condition:
            return False
        if controls:
            source = parent(key, "noise") if kind(key) == "SamplerCustomAdvanced" else key
            if source != key and kind(source) != "RandomNoise":
                return False
            if inputs(source).get("noise_seed", inputs(source).get("seed")) != controls["seed"]:
                return False
        video = parent(key, "latent_image")
        if kind(video) == "LTXVConcatAVLatent":
            return parent(video, "video_latent", slot) == latent
        return parent(key, "latent_image", slot) == latent

    def sampled(key):
        return parent(key, "av_latent") if kind(key) == "LTXVSeparateAVLatent" else key

    def valid_output(key):
        prefix = inputs(key).get("filename_prefix", inputs(key).get("output_prefix"))
        if controls and prefix != controls["output_prefix"]:
            return False
        stream = parent(key, "video") if kind(key) == "SaveVideo" else key
        if kind(stream) not in {"VHS_VideoCombine", "CreateVideo"}:
            return False
        decode = parent(stream, "images")
        if kind(decode) not in {"VAEDecodeTiled", "VAEDecode"}:
            return False
        # Both official graphs crop IC-LoRA tokens before decoding. In
        # Union's second pass the crop precedes the latent upsampler.
        crop = parent(decode, "samples", 2)
        refine = None
        if not crop and guide:
            refine = sampled(parent(decode, "samples"))
            concat = parent(refine, "latent_image")
            if kind(concat) != "LTXVConcatAVLatent":
                return False
            still = parent(concat, "video_latent")
            up = parent(still, "latent")
            if not active_image(still) or kind(up) != "LTXVLatentUpsampler":
                return False
            crop = parent(up, "samples", 2)
        if kind(crop) != "LTXVCropGuides":
            return False
        control = parent(crop, "positive")
        if (kind(control) != "LTXAddVideoICLoRAGuide" or parent(crop, "negative", 1) != control
                or not enabled(control, "strength") or inputs(control).get("frame_idx", 0) != 0):
            return False
        if (control != guide if guide else parent(control, "image") != draw):
            return False
        start = parent(control, "latent")
        if not active_image(start) or kind(parent(start, "latent")) != "EmptyLTXVLatentVideo":
            return False
        loader = parent(control, "latent_downscale_factor", 1)
        base = parent(loader, "model")
        if (kind(loader) != "LTXICLoRALoaderModelOnly" or not enabled(loader, "strength_model")
                or weights not in weight_name(graph, loader, "lora_name")
                or kind(base) not in {"UNETLoader", "CheckpointLoaderSimple"}
                or "ltx-2.5" not in (weight_name(graph, base, "unet_name") or weight_name(graph, base, "ckpt_name"))):
            return False
        if controls and any(prompt_value(control, name) != controls[name + "_prompt"]
                            for name in ("positive", "negative")):
            return False
        primary = sampled(parent(crop, "latent"))
        return sampler(primary, loader, control, control, 2) and (
            not refine or sampler(refine, loader, crop, still, 0)
        )

    outputs = [key for key in graph if kind(key) in {"SaveVideo", "VHS_VideoCombine"} and valid_output(key)]
    if requested_output and requested_output in outputs:
        return requested_output
    if requested_output or len(outputs) != 1:
        raise ValueError(f"Select a single sampled video output connected to the IC-LoRA guide, opening frame and LTX-2.5 {weights} weights")
    return outputs[0]


def verify_resolved_tracks(graph: dict, payload: str, width: int, height: int, frames: int,
                           fps: int, requested_output: str = "", *, opening: str, controls=None) -> str:
    """Check actual values after resolving both sidecar bindings and placeholders."""
    require_track_canvas(width, height)
    output = tracked_output(graph, requested_output, opening=opening, controls=controls)
    verify_timing(graph, width, height, frames, fps, payload=payload)
    return output


def verify_timing(graph, width, height, frames, fps, *, payload=None):
    expected = {
        "EmptyLTXVLatentVideo": {"length": frames, "width": width, "height": height},
        "LTXVEmptyLatentAudio": {"frames_number": frames, "frame_rate": fps},
        "LTXVConditioning": {"frame_rate": fps},
        "CreateVideo": {"fps": fps},
        "VHS_VideoCombine": {"frame_rate": fps},
    }
    if payload is not None:
        expected["LTXVDrawTracks"] = {"tracks": payload, "width": width, "height": height}
    for node in graph.values():
        kind = node.get("class_type")
        for name, value in expected.get(kind, {}).items():
            if (node.get("inputs") or {}).get(name) != value:
                raise ValueError(f"Bind {kind}.{name} directly to the shot's IC-LoRA controls")


def direct_track_binding(graph: dict, manifest: dict) -> bool:
    targets = (manifest.get("bindings") or {}).get(CONTROL, [])
    if isinstance(targets, dict):
        targets = [targets]
    for node_id, node in graph.items():
        if node.get("class_type") != "LTXVDrawTracks":
            continue
        if (node.get("inputs") or {}).get("tracks") == "{" + CONTROL + "}":
            return True
        return any(str(t.get("node_id")) == node_id and t.get("input") == "tracks" for t in targets)
    return False
