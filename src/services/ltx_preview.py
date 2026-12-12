"""Small, offline LTX-Video 0.9.6 distilled runtime for standalone image-to-video drafts."""

from __future__ import annotations

import gc
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from src.services.ltx_preview_assets import LTX_WEIGHTS, T5_WEIGHTS, verify_assets


@dataclass(frozen=True)
class PreviewSettings:
    width: int = 512
    height: int = 288
    frames: int = 49
    seed: int = 42
    fps: int = 24

    def __post_init__(self):
        if (
            any(
                type(side) is not int or side % 32 or not 192 <= side <= 640
                for side in (self.width, self.height)
            )
            or self.width * self.height > 640 * 352
        ):
            raise ValueError("Use multiples of 32 from 192 to 640 and at most 640 x 352 pixels")
        if type(self.frames) is not int or self.frames not in (25, 49, 73):
            raise ValueError("Use 25, 49 or 73 frames (8n + 1)")
        if type(self.seed) is not int or not 0 <= self.seed < 2**32:
            raise ValueError("Seed must be an unsigned 32-bit integer")
        if type(self.fps) is not int or self.fps != 24:
            raise ValueError("Preview playback requires 24 fps")

    @property
    def grid(self):
        return (self.frames - 1) // 8 + 1, self.height // 32, self.width // 32


def _read_weights(path, prefix):
    from safetensors import safe_open

    with safe_open(path, framework="pt", device="cpu") as store:
        return {key: store.get_tensor(key) for key in store.keys() if key.startswith(prefix)}


def _schedule(path: Path) -> tuple[float, ...]:
    from safetensors import safe_open

    with safe_open(path, framework="pt", device="cpu") as store:
        cfg = json.loads(store.metadata()["config"])
    values = tuple(cfg["allowed_inference_steps"]) + (0.0,)
    if len(values) != 9 or values[0] != 1 or not all(a > b for a, b in zip(values, values[1:])):
        raise ValueError("Unexpected 2B distilled sampling schedule")
    return values


def _stream_encoder(model, tokens):
    """Expand one FP8 T5 block at a time. This encoder is deliberately single use."""
    encoder = model.encoder

    def expand(layer, _inputs):
        layer.float()

    def release(layer, _inputs, _output):
        layer.to_empty(device="meta")

    for block in encoder.block:
        block.register_forward_pre_hook(expand)
        block.register_forward_hook(release)
    encoder.final_layer_norm.float()
    # Embedding only reads rows selected by the input. Index bytes first because
    # CPU torch kernels do not universally implement index_select on FP8.
    import torch

    weights = encoder.embed_tokens.weight
    rows = weights.view(torch.uint8)[tokens.input_ids].view(weights.dtype).float()
    return encoder(inputs_embeds=rows, attention_mask=tokens.attention_mask).last_hidden_state


def _encode_text(root: Path, prompt: str):
    import torch
    from transformers import T5Config, T5EncoderModel, T5Tokenizer

    # Match the Diffusers LTX conditioning window. T5 uses relative positions.
    tokenizer = T5Tokenizer.from_pretrained(
        root / "tokenizer", local_files_only=True, model_max_length=256
    )
    tokens = tokenizer(prompt, return_tensors="pt")
    if tokens.input_ids.shape[1] > 256:
        raise ValueError("Shorten the prompt to at most 256 T5 tokens")
    config = T5Config.from_pretrained(root / "text_encoder", local_files_only=True)
    with torch.device("meta"):
        model = T5EncoderModel(config)
    model.load_state_dict(_read_weights(root / T5_WEIGHTS, ""), assign=True, strict=True)
    return _stream_encoder(model.eval(), tokens)


def _load_network(root: Path, component: str, device: str, dtype):
    import torch
    from diffusers import AutoencoderKLLTXVideo, LTXVideoTransformer3DModel
    from diffusers.loaders.single_file_utils import (
        convert_ltx_transformer_checkpoint_to_diffusers,
        convert_ltx_vae_checkpoint_to_diffusers,
    )

    if component == "transformer":
        folder = "transformer"
        cls = LTXVideoTransformer3DModel
        convert = convert_ltx_transformer_checkpoint_to_diffusers
        prefix = "model.diffusion_model."
    else:
        folder = "vae"
        cls = AutoencoderKLLTXVideo
        convert = convert_ltx_vae_checkpoint_to_diffusers
        prefix = "vae."
    config = cls.load_config(root / folder, local_files_only=True)
    with torch.device("meta"):
        model = cls.from_config(config)
    state = convert(_read_weights(root / LTX_WEIGHTS, prefix))
    model.load_state_dict(state, assign=True, strict=True)
    if component == "encoder":
        model.decoder = None
    if component == "decoder":
        model.encoder = None
    return model.eval().to(device=device, dtype=dtype)


def _encode_frame(vae, image):
    import numpy as np
    import torch

    pixels = torch.from_numpy(np.array(image)).permute(2, 0, 1).float() / 127.5 - 1
    pixels = pixels[None, :, None].to(device=vae.device, dtype=vae.dtype)
    z = vae.encode(pixels).latent_dist.mode().float()
    normalized = (z - vae.latents_mean.view(1, -1, 1, 1, 1)) / vae.latents_std.view(1, -1, 1, 1, 1)
    return normalized.flatten(2).transpose(1, 2).contiguous()


def _coordinates(settings: PreviewSettings):
    import torch

    frames, height, width = settings.grid
    # The causal encoder maps the first token to frame 0, then frames 1, 9, 17, ...
    seconds = (torch.arange(frames) * 8 - 7).clamp_min(0).float() / settings.fps
    axes = (seconds, torch.arange(height).float() * 32, torch.arange(width).float() * 32)
    return torch.stack(torch.meshgrid(*axes, indexing="ij")).reshape(1, 3, -1)


def _guide_cells(settings, region):
    """Select token centers in fitted image coordinates, in encoder row-major order."""
    if (
        not isinstance(region, (tuple, list))
        or len(region) != 4
        or any(type(v) not in (float, int) for v in region)
    ):
        raise ValueError("Guide region requires four numeric coordinates")
    left, top, right, bottom = region
    if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
        raise ValueError(
            "Guide region must satisfy 0 <= left < right <= 1 and 0 <= top < bottom <= 1"
        )
    _, height, width = settings.grid
    cells = [
        y * width + x
        for y in range(height)
        for x in range(width)
        if left <= (x + 0.5) / width < right and top <= (y + 0.5) / height < bottom
    ]
    if not cells:
        raise ValueError("Guide region must include the center of at least one 32 x 32 cell")
    return cells


def _sample(
    network,
    first,
    text,
    settings,
    schedule,
    generator,
    progress,
    *,
    references=None,
    guide_region=None,
):
    import torch

    device, dtype = network.device, network.dtype
    frames, height, width = settings.grid
    count = height * width
    coords = _coordinates(settings).to(device)
    # Nonzero references have their own tokens at exact pixel-frame times.
    # The causal video grid groups eight frames per token. Replacing a grid
    # slice with a still would wrongly constrain all eight frames in the group.
    reference_count = 0
    selection = None
    if references:
        ids = sorted(references)
        points = coords[:, :, :count].repeat(1, 1, len(ids))
        for index, frame in enumerate(ids):
            points[:, 0, index * count : (index + 1) * count] = frame / settings.fps
        guides = torch.cat([references[frame] for frame in ids], dim=1)
        if guide_region is not None:
            cells = _guide_cells(settings, guide_region)
            selection = torch.tensor(
                [i * count + cell for i in range(len(ids)) for cell in cells],
                device="cpu",
                dtype=torch.long,
            )
            indices = selection.to(device)
            points = points.index_select(2, indices)
            guides = guides.index_select(1, indices)
        coords = torch.cat([points, coords], dim=2)
        reference_count = guides.shape[1]
        # Keep the base sampling and decode noise identical in paired runs.
        # Each time point has a separate stream, so adding an earlier point
        # leaves the existing tail and the ordinary video noise unchanged.
        guide_rngs = [
            torch.Generator(device="cpu").manual_seed(
                settings.seed ^ 0xA511E9B3 ^ (settings.frames - 1 - frame)
            )
            for frame in ids
        ]
    text = text.to(device=device, dtype=dtype)

    def noise(shape):
        return torch.randn(shape, generator=generator, device="cpu").to(device)

    x = noise((1, frames * count, 128))
    for i, (sigma, following) in enumerate(zip(schedule, schedule[1:]), start=1):
        progress(f"step {i}/{len(schedule) - 1}")
        scale = 0.15 * sigma**2
        x[:, :count] = first + noise(first.shape) * scale
        model_input = x
        if reference_count:
            jitter = torch.cat(
                [torch.randn(first.shape, generator=rng, device="cpu") for rng in guide_rngs],
                dim=1,
            )
            # Draw the full noise field before selecting cells so overlapping
            # regions retain exactly the same noise across paired runs.
            if selection is not None:
                jitter = jitter.index_select(1, selection)
            model_input = torch.cat([guides + jitter.to(device) * scale, x], dim=1)
        times = torch.full(model_input.shape[:2], 1000.0 * sigma, device=device)
        times[:, : reference_count + count] = 0
        velocity = network(
            hidden_states=model_input.to(dtype),
            encoder_hidden_states=text,
            encoder_attention_mask=None,
            timestep=times,
            video_coords=coords,
            return_dict=False,
        )[0][:, reference_count:]
        # Rectified-flow stochastic sampling, with the per-checkpoint sigmas.
        clean = x - velocity.float() * sigma
        x = clean * (1 - following) + noise(x.shape) * following if following else clean
    x[:, :count] = first
    return x.transpose(1, 2).reshape(1, 128, frames, height, width).contiguous()


def _decode(vae, latents, generator):
    import torch

    mean = vae.latents_mean.view(1, -1, 1, 1, 1)
    std = vae.latents_std.view(1, -1, 1, 1, 1)
    z = latents * std + mean
    noise = torch.randn(z.shape, generator=generator, device="cpu").to(z.device)
    z = (0.975 * z + 0.025 * noise).to(vae.dtype)
    timestep = torch.tensor([0.05], device=z.device, dtype=vae.dtype)
    rgb = vae.decode(z, timestep, return_dict=False)[0][0].cpu().float()
    if not torch.isfinite(rgb).all():
        raise ValueError("Decoder returned invalid pixel values")
    pixels = ((rgb + 1) * 127.5).round().clamp_(0, 255).byte()
    return pixels.permute(1, 2, 3, 0).contiguous().numpy()


def _release(device):
    import torch

    gc.collect()
    if device == "mps":
        torch.mps.synchronize()
        torch.mps.empty_cache()


def validate_reference_frames(indices, settings: PreviewSettings, guide_region=None):
    if len(indices) > 3:
        raise ValueError("Use at most three additional keyframes including the end frame")
    if any(type(i) is not int or not 0 < i < settings.frames for i in indices):
        raise ValueError(f"Additional keyframe indices must be from 1 to {settings.frames - 1}")
    if len(set(indices)) != len(indices):
        raise ValueError("Duplicate keyframe index")
    if guide_region is not None:
        if not indices:
            raise ValueError("Guide region requires a last frame or an intermediate keyframe")
        _guide_cells(settings, guide_region)


def generate_frames(
    root: Path,
    image,
    prompt: str,
    settings: PreviewSettings,
    *,
    device: str,
    references: Mapping[int, object] | None = None,
    guide_region=None,
    progress: Callable[[str], None] = lambda _: None,
):
    """Generate RGB frames locally, with no database or service mutations."""
    if not prompt.strip() or len(prompt) > 3000:
        raise ValueError("Provide a nonempty caption up to 3000 characters")
    references = references or {}
    validate_reference_frames(list(references), settings, guide_region)
    for still in (image, *references.values()):
        if still.size != (settings.width, settings.height) or still.mode != "RGB":
            raise ValueError("Expected a fitted RGB keyframe")
    if device not in ("cpu", "mps"):
        raise ValueError("Select cpu or mps")
    import torch

    if device == "mps" and not torch.backends.mps.is_available():
        raise RuntimeError("MPS is unavailable. Use --device cpu to run explicitly on CPU.")
    dtype = torch.bfloat16 if device == "mps" else torch.float32
    generator = torch.Generator(device="cpu").manual_seed(settings.seed)
    progress("verify assets")
    verify_assets(root)
    schedule = _schedule(root / LTX_WEIGHTS)
    with torch.inference_mode():
        progress("encode prompt")
        text = _encode_text(root, prompt)
        _release(device)
        progress("encode keyframe")
        encoder = _load_network(root, "encoder", device, dtype)
        first = _encode_frame(encoder, image)
        guides = {i: _encode_frame(encoder, still) for i, still in references.items()}
        del encoder
        _release(device)
        progress("load transformer")
        latents = _sample(
            _load_network(root, "transformer", device, dtype),
            first,
            text,
            settings,
            schedule,
            generator,
            progress,
            references=guides,
            guide_region=guide_region,
        )
        _release(device)
        progress("decode frames")
        frames = _decode(_load_network(root, "decoder", device, dtype), latents, generator)
        _release(device)
    if frames.shape != (settings.frames, settings.height, settings.width, 3):
        raise ValueError(f"Unexpected decoder shape {frames.shape}")
    return frames
