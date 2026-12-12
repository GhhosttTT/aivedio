"""LTX-2.5 Union Control. Resolve only the annotator feeding the sampled guide."""

from __future__ import annotations

from src.services import motion_tracks

PROFILES = {mode: f"ltx_2_5_union_{mode}" for mode in ("depth", "canny", "pose")}


def mode(plan: dict | None) -> str:
    spec = plan.get("shot_spec") if isinstance(plan, dict) else None
    return str(spec.get("union_control") or "") if isinstance(spec, dict) else ""


def independent_shot(plan: dict | None) -> bool:
    return bool(mode(plan) or motion_tracks.plan_tracks(plan))


def independent_scene(scene) -> bool:
    return independent_shot({"shot_spec": getattr(scene, "shot_spec", None)})


def has_graph(graph: dict) -> bool:
    return isinstance(graph, dict) and any(
        isinstance(n, dict) and n.get("class_type") == "LTXICLoRALoaderModelOnly"
        and ("union-control" in motion_tracks.weight_name(graph, key, "lora_name")
             or not motion_tracks.weight_name(graph, key, "lora_name"))
        for key, n in graph.items()
    )


def inspect_graph(graph: dict, output: str = "", *, opening: str | None = None,
                  driving: str | None = None, expected_mode: str = "", controls=None) -> dict:
    """Follow image ports only. Preview branches and unconnected annotators do not count."""
    def parent(key, port):
        link = graph[key]["inputs"].get(port)
        if not (isinstance(link, list) and len(link) == 2 and link[1] == 0 and str(link[0]) in graph):
            raise ValueError(f"Union Control requires a connected image or video input at {key}.{port}")
        return str(link[0])

    def image_source(key):
        seen = set()
        ports = {"ResizeImageMaskNode": "input", "ImageScale": "image", "ImageScaleBy": "image",
                 "Reroute": "input"}
        while graph[key]["class_type"] in ports:
            if key in seen:
                raise ValueError("Cyclic Union Control graph")
            seen.add(key)
            key = parent(key, ports[graph[key]["class_type"]])
        return key

    guides = [i for i, n in graph.items() if n.get("class_type") == "LTXAddVideoICLoRAGuide"]
    if len(guides) != 1 or graph[guides[0]]["inputs"].get("frame_idx", 0) != 0:
        raise ValueError("Union Control requires one whole-clip IC-LoRA guide starting at frame 0")
    annotator = image_source(parent(guides[0], "image"))
    kind = graph[annotator]["class_type"]
    if kind == "VideoDepthAnythingOutput":
        selected = "depth"
        processor = parent(annotator, "depths")
        if graph[processor]["class_type"] != "VideoDepthAnythingProcess":
            raise ValueError("Connect VideoDepthAnythingProcess to the depth output")
        source = image_source(parent(processor, "images"))
    elif kind in {"CannyEdgePreprocessor", "DWPreprocessor"}:
        selected = "pose" if kind == "DWPreprocessor" else "canny"
        if selected == "pose" and graph[annotator]["inputs"].get("detect_body", "enable") != "enable":
            raise ValueError("Enable body detection in DWPreprocessor for pose control")
        source = image_source(parent(annotator, "image"))
    else:
        raise ValueError("Connect depth, canny or pose to the Union Control guide")
    if expected_mode and selected != expected_mode:
        raise ValueError(f"Union Control requested {expected_mode}, connected annotator is {selected}")
    if graph[source]["class_type"] != "GetVideoComponents":
        raise ValueError("Union Control must read frames from GetVideoComponents")
    loader = parent(source, "video")
    if graph[loader]["class_type"] != "LoadVideo" or (
        driving is not None and graph[loader]["inputs"].get("file") != driving
    ):
        raise ValueError("Bind driving_video directly to the connected LoadVideo.file")
    saved = motion_tracks.conditioned_output(
        graph, output, opening=opening, weights="union-control-ref0.5", guide=guides[0], controls=controls,
    )
    return {"mode": selected, "output": saved, "loader": loader}


def verify(graph, output, width, height, frames, fps, *, opening, driving, expected_mode="", controls=None):
    motion_tracks.require_track_canvas(width, height)
    result = inspect_graph(graph, output, opening=opening, driving=driving, expected_mode=expected_mode, controls=controls)
    motion_tracks.verify_timing(graph, width, height, frames, fps)
    return result
