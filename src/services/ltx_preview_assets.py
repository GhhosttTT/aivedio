"""Pinned LTX-Video image-to-video preview assets. No network activity on import."""

import hashlib
from dataclasses import dataclass
from pathlib import Path

MODEL_DIR = Path(__file__).resolve().parents[2] / "models" / "ltx-preview"
LTX_WEIGHTS = "ltxv-2b-0.9.6-distilled-04-25.safetensors"
T5_WEIGHTS = "t5xxl_fp8_e4m3fn.safetensors"


@dataclass(frozen=True)
class Asset:
    name: str
    repo: str
    hf_revision: str
    ms_revision: str
    size: int
    sha256: str

    def url(self, source: str) -> str:
        if source == "modelscope":
            return (
                f"https://modelscope.cn/models/{self.repo}/resolve/{self.ms_revision}/{self.name}"
            )
        return f"https://huggingface.co/{self.repo}/resolve/{self.hf_revision}/{self.name}"

    def verify(self, path: Path) -> None:
        if not path.is_file() or path.stat().st_size != self.size:
            raise ValueError(f"{self.name}: missing or wrong size (expected {self.size} bytes)")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != self.sha256:
            raise ValueError(f"{path}: SHA-256 mismatch")


# Architecture and tokenizer only from the Diffusers distribution. The noise
# schedule is supplied by the distilled checkpoint itself.
ASSETS = (
    Asset(
        LTX_WEIGHTS,
        "Lightricks/LTX-Video",
        "8984fa25007f376c1a299016d0957a37a2f797bb",
        "741d934b035845cf52be378d2773899356abb119",
        6340744028,
        "94891bd4bd08de30d484befbfc54fdcffe6d1596a131baad700b9baa5e1de86b",
    ),
    Asset(
        T5_WEIGHTS,
        "comfyanonymous/flux_text_encoders",
        "6af2a98e3f615bdfa612fbd85da93d1ed5f69ef5",
        "fc06059cf649cb061034d7f78556b453ffddd1bd",
        4893934904,
        "7d330da4816157540d6bb7838bf63a0f02f573fc48ca4d8de34bb0cbfd514f09",
    ),
    Asset(
        "tokenizer/spiece.model",
        "Lightricks/LTX-Video-0.9.5",
        "e58e28c39631af4d1468ee57a853764e11c1d37e",
        "ad3c5270c67ecf45f08f82370969447089465d65",
        791656,
        "d60acb128cf7b7f2536e8f38a5b18a05535c9e14c7a355904270e15b0945ea86",
    ),
    Asset(
        "text_encoder/config.json",
        "Lightricks/LTX-Video-0.9.5",
        "e58e28c39631af4d1468ee57a853764e11c1d37e",
        "ad3c5270c67ecf45f08f82370969447089465d65",
        786,
        "0f6c83e8eeab10c1510bcb1c991287000b6448e1cc56362b322ed72fc12e38c4",
    ),
    Asset(
        "transformer/config.json",
        "Lightricks/LTX-Video-0.9.5",
        "e58e28c39631af4d1468ee57a853764e11c1d37e",
        "ad3c5270c67ecf45f08f82370969447089465d65",
        500,
        "ce265f6df6494b12121082ce148b2c580f8840921614768fdc1fc921a29685a2",
    ),
    Asset(
        "vae/config.json",
        "Lightricks/LTX-Video-0.9.5",
        "e58e28c39631af4d1468ee57a853764e11c1d37e",
        "ad3c5270c67ecf45f08f82370969447089465d65",
        1251,
        "fdf9d40b5a5d0ca3b1379a6d3f1753fb8627dee4927bb98e5ebadd14e4a3e4cb",
    ),
    Asset(
        "tokenizer/tokenizer_config.json",
        "Lightricks/LTX-Video-0.9.5",
        "e58e28c39631af4d1468ee57a853764e11c1d37e",
        "ad3c5270c67ecf45f08f82370969447089465d65",
        20648,
        "1b34a8ab54163b0702e2de51171caaf55c20d30168fb960c791175f397c2dd43",
    ),
    Asset(
        "tokenizer/special_tokens_map.json",
        "Lightricks/LTX-Video-0.9.5",
        "e58e28c39631af4d1468ee57a853764e11c1d37e",
        "ad3c5270c67ecf45f08f82370969447089465d65",
        2543,
        "7a1985a994c41886db38c719d2a3d2f40606663cc19d7c5d6a85d349320e06d2",
    ),
)


def verify_assets(root: Path) -> None:
    for asset in ASSETS:
        asset.verify(root / asset.name)
