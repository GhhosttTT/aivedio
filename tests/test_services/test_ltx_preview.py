"""Small offline checks. No external model downloads in CI."""

import hashlib
import io
import json
import shutil
from types import SimpleNamespace

import pytest
from PIL import Image

from scripts import render_ltx_preview as cli
from src.services import ltx_preview as preview


@pytest.mark.parametrize(
    "kwargs",
    [{"width": 193}, {"width": 640, "height": 640}, {"frames": 24}, {"fps": 0}, {"seed": -1}],
)
def test_invalid_config_rejected(kwargs):
    with pytest.raises(ValueError):
        preview.PreviewSettings(**kwargs)


def test_grid_uses_causal_first_frame():
    assert preview.PreviewSettings().grid == (7, 9, 16)
    assert preview.PreviewSettings(288, 512, 73).grid == (10, 16, 9)


def test_keyframe_fit():
    data = io.BytesIO()
    Image.new("RGBA", (400, 300), "blue").save(data, format="PNG")
    frame = cli._keyframe(data.getvalue(), preview.PreviewSettings())
    assert frame.mode == "RGB"
    assert frame.size == (512, 288)


def test_output_is_never_reused_or_written_in_projects(tmp_path, monkeypatch):
    from src.config import settings

    monkeypatch.setattr(settings, "STORAGE_PATH", str(tmp_path))
    config = preview.PreviewSettings()
    with pytest.raises(ValueError, match="projects"):
        cli.render(b"", "draft", tmp_path / "projects/3/output", config, tmp_path, "mps")
    with pytest.raises(FileExistsError):
        cli.render(b"", "draft", tmp_path, config, tmp_path, "mps")
    assert not list(tmp_path.iterdir())


def test_publication_rollback(tmp_path):
    item = tmp_path / "one"
    item.write_text("draft")
    with pytest.raises(FileNotFoundError):
        cli._publish(tmp_path / "new", [item, tmp_path / "missing"])
    assert not (tmp_path / "new").exists()
    assert item.read_text() == "draft"


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="Requires FFmpeg"
)
@pytest.mark.parametrize("black", [True, False])
def test_real_mp4_publication_and_quality_evidence(tmp_path, monkeypatch, black):
    np = pytest.importorskip("numpy")
    pytest.importorskip("cv2")
    config = preview.PreviewSettings(320, 192, 25)
    frames = np.zeros((25, 192, 320, 3), dtype=np.uint8)
    if not black:
        frames.fill(105)
        for i, frame in enumerate(frames):
            frame[35:100, 30 + i * 6 : 90 + i * 6, :] = 236
    data = io.BytesIO()
    Image.fromarray(frames[0]).save(data, format="PNG")
    monkeypatch.setattr(cli, "_check_runtime", lambda: None)
    monkeypatch.setattr(cli, "generate_frames", lambda *args, **kwargs: frames)
    out = tmp_path / "run01"
    args = (data.getvalue(), "moving", out, config, tmp_path, "cpu")
    if black:
        with pytest.raises(ValueError, match="black"):
            cli.render(*args)
        assert not out.exists()
        return
    report = cli.render(*args)
    assert sorted(p.name for p in out.iterdir()) == ["keyframe.png", "preview.json", "preview.mp4"]
    saved = json.loads((out / "preview.json").read_text())
    assert saved["draft"] and saved["metrics"]["sampled_frames"] == 25
    assert saved["first_frame"]["score"] >= 4.0
    assert saved["metrics"]["motion_energy"] > 0
    assert report["video_sha256"] == hashlib.sha256((out / "preview.mp4").read_bytes()).hexdigest()


def test_sampling_uses_schedule_and_relocks_first_frame():
    torch = pytest.importorskip("torch")
    config = preview.PreviewSettings(192, 192, 25)
    coords = preview._coordinates(config)
    assert coords.shape == (1, 3, 144)
    assert coords[0, 0, ::36].tolist() == pytest.approx([0, 1 / 24, 9 / 24, 17 / 24])
    calls = []

    class Network:
        device = "cpu"
        dtype = torch.float32

        def __call__(self, **kwargs):
            calls.append(kwargs["timestep"])
            return (torch.ones_like(kwargs["hidden_states"]),)

    first = torch.full((1, 36, 128), 4.0)

    def sample():
        return preview._sample(
            Network(),
            first,
            torch.zeros(1, 2, 4),
            config,
            (1.0, 0.4219, 0.0),
            torch.Generator().manual_seed(32),
            lambda _: None,
        )

    first_run = sample()
    assert len(calls) == 2
    assert torch.equal(calls[0][:, :36], torch.zeros(1, 36))
    assert calls[1][0, -1].item() == pytest.approx(421.9)
    assert torch.equal(first_run[:, :, 0].flatten(2).transpose(1, 2), first)
    assert torch.equal(first_run, sample())


def test_layerwise_fp8_t5_matches_full_expansion():
    torch = pytest.importorskip("torch")
    pytest.importorskip("transformers")
    from copy import deepcopy
    from transformers import T5Config, T5EncoderModel

    config = T5Config(
        vocab_size=32,
        d_model=32,
        d_kv=8,
        d_ff=64,
        num_layers=2,
        num_heads=4,
        feed_forward_proj="gated-gelu",
    )
    with torch.inference_mode():
        model = T5EncoderModel(config).eval().to(torch.float8_e4m3fn)
        tokens = SimpleNamespace(
            input_ids=torch.tensor([[4, 5, 6, 2]]), attention_mask=torch.ones((1, 4))
        )
        expected = deepcopy(model).float()(**vars(tokens)).last_hidden_state
        output = preview._stream_encoder(model, tokens)
        torch.testing.assert_close(output, expected)
        assert all(p.is_meta for p in model.encoder.block.parameters())
