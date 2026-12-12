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


def tracked_output(graph: dict, requested_output: str = "", *, opening: str | None = None) -> str:
    draws = [i for i, n in graph.items() if n.get("class_type") == "LTXVDrawTracks"]
    if len(draws) != 1:
        raise ValueError("Expected exactly one LTXVDrawTracks node")
    return conditioned_output(graph, requested_output, opening=opening, weights="motion-track-control-ref0.5",
                              draw=draws[0])


def conditioned_output(graph: dict, requested_output: str, *, opening: str | None, weights: str,
                       guide: str | None = None, draw: str | None = None) -> str:
    """Follow the conditioned video latent through sampling, optional refinement and decoding."""
    def kind(node_id):
        return graph.get(node_id, {}).get("class_type")

    def inputs(node_id):
        return graph[node_id].get("inputs") or {}

    def upstream(node_id, ports):
        for name in ports:
            link = inputs(node_id).get(name)
            if isinstance(link, list) and len(link) == 2 and isinstance(link[1], int) and str(link[0]) in graph:
                yield str(link[0])

    def path(node_id, ports, connections):
        seen = set()
        pending = list(upstream(node_id, ports))
        while pending:
            parent = pending.pop()
            if parent in seen:
                continue
            seen.add(parent)
            pending.extend(upstream(parent, connections.get(kind(parent), ())))
        return seen

    def enabled(node_id, name):
        value = inputs(node_id).get(name, 1)
        if isinstance(value, list):
            value = next((inputs(i).get("value") for i in upstream(node_id, [name])), None)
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

    def filename(node_id, name):
        value = inputs(node_id).get(name)
        if isinstance(value, list):
            value = next((inputs(i).get("value") for i in upstream(node_id, [name])), None)
        return str(value or "").lower().replace("_", "-")

    def active_image(i):
        return (kind(i) == "LTXVImgToVideoInplace" and enabled(i, "strength")
                and boolean(inputs(i).get("bypass", False)) is False
                and any(kind(j) == "LoadImage" and (opening is None or inputs(j).get("image") == opening)
                        for j in path(i, ["image"], {
                            "ResizeImageMaskNode": ["input"], "ImageScale": ["image"], "ImageScaleBy": ["image"],
                            "LTXVPreprocess": ["image"], "Reroute": ["input"],
                        })))

    starts = {i for i in graph if active_image(i)
              and any(kind(j) == "EmptyLTXVLatentVideo" for j in upstream(i, ["latent"]))}
    guides = {i for i in graph if kind(i) == "LTXAddVideoICLoRAGuide" and enabled(i, "strength")
              and (i == guide if guide else inputs(i).get("image") == [draw, 0])
              and starts.intersection(upstream(i, ["latent"]))}
    loaders = set()
    for i in graph:
        if kind(i) != "LTXICLoRALoaderModelOnly":
            continue
        if weights not in filename(i, "lora_name") or not enabled(i, "strength_model"):
            continue
        if any("ltx-2.5" in (filename(j, "unet_name") or filename(j, "ckpt_name"))
               for j in upstream(i, ["model"]) if kind(j) in {"UNETLoader", "CheckpointLoaderSimple"}):
            loaders.add(i)
    samplers = set()
    for i in graph:
        if kind(i) not in {"SamplerCustomAdvanced", "SamplerCustom", "KSampler", "KSamplerAdvanced"}:
            continue
        model = path(i, ["model", "guider"], {"CFGGuider": ["model"], "BasicGuider": ["model"]})
        conditioning = path(i, ["positive", "guider"], {
            "CFGGuider": ["positive"], "BasicGuider": ["conditioning"], "LTXVConditioning": ["positive"],
        })
        latent = path(i, ["latent_image"], {"LTXVConcatAVLatent": ["video_latent"]})
        if any(inputs(guide).get("latent_downscale_factor") == [loader, 1]
               for loader in model & loaders for guide in conditioning & guides & latent):
            samplers.add(i)
    # The Union export crops the guide tokens after pass one and decodes
    # a second sampler. Follow its video input, never its audio-only branch.
    if guide:
        primary = samplers.copy()
        refinements = {i for i in graph if active_image(i)
                       and any(kind(j) == "LTXVLatentUpsampler" and path(j, ["samples"], {
                           "LTXVCropGuides": ["latent"], "LTXVSeparateAVLatent": ["av_latent"],
                       }) & primary for j in upstream(i, ["latent"]))}
        for i in graph:
            if kind(i) in {"SamplerCustomAdvanced", "SamplerCustom", "KSampler", "KSamplerAdvanced"} and (
                path(i, ["latent_image"], {"LTXVConcatAVLatent": ["video_latent"]}) & refinements
            ):
                samplers.add(i)
    outputs = [i for i in graph if kind(i) in {"SaveVideo", "VHS_VideoCombine"}
               and path(i, ["video", "images"], {
                   "CreateVideo": ["images"], "VAEDecodeTiled": ["samples"], "VAEDecode": ["samples"],
                   "LTXVCropGuides": ["latent"], "LTXVSeparateAVLatent": ["av_latent"],
               }) & samplers]
    if requested_output and requested_output in outputs:
        return requested_output
    if requested_output or len(outputs) != 1:
        raise ValueError(f"Select a single sampled video output connected to the IC-LoRA guide, opening frame and LTX-2.5 {weights} weights")
    return outputs[0]


def verify_resolved_tracks(graph: dict, payload: str, width: int, height: int, frames: int,
                           fps: int, requested_output: str = "", *, opening: str) -> str:
    """Check actual values after resolving both sidecar bindings and placeholders."""
    require_track_canvas(width, height)
    output = tracked_output(graph, requested_output, opening=opening)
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
