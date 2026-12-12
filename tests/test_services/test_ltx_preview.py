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


@pytest.mark.parametrize("indices", [[0], [True], [-1], [25], [1.5], [4, 4], [1, 2, 3, 4]])
def test_guide_indices_checked_before_inference(indices):
    with pytest.raises(ValueError):
        preview.validate_reference_frames(indices, preview.PreviewSettings(frames=25))


@pytest.mark.parametrize(
    "region",
    [
        [0, 0, 1],
        [-0.1, 0, 1, 1],
        [0, 0, 1, 1.2],
        [0.7, 0, 0.6, 1],
        [0, 0, 1, 0],
        [0, 0, 0.01, 0.01],
        [False, 0, 1, 1],
        [0, 0, float("nan"), 1],
    ],
)
def test_invalid_guide_region(region):
    with pytest.raises(ValueError, match="Guide region"):
        preview.validate_reference_frames([24], preview.PreviewSettings(), region)


def test_guide_region_requires_extra_keyframe_before_reading_files(tmp_path, capsys):
    with pytest.raises(SystemExit):
        cli.main(
            [
                "--first-frame",
                "absent.png",
                "--prompt",
                "test",
                "--guide-region",
                "0",
                "0",
                "0.5",
                "0.5",
                "--output-dir",
                str(tmp_path),
            ]
        )
    assert "Guide region requires" in capsys.readouterr().err


def test_region_uses_fitted_grid_centers_and_half_open_bounds():
    settings = preview.PreviewSettings(256, 192, 25)
    assert preview._guide_cells(settings, (1 / 16, 0.25, 5 / 16, 0.75)) == [8, 9, 16, 17, 24, 25]


def test_last_frame_and_index_cannot_collide(tmp_path, capsys):
    with pytest.raises(SystemExit) as error:
        cli.main(
            [
                "--first-frame",
                "absent.png",
                "--frames",
                "25",
                "--prompt",
                "draft",
                "--keyframe",
                "24",
                "end.png",
                "--last-frame",
                "other.png",
                "--output-dir",
                str(tmp_path),
            ]
        )
    assert error.value.code == 2
    assert "Duplicate keyframe" in capsys.readouterr().err


def test_conditioning_coordinates_noise_and_output_alignment():
    torch = pytest.importorskip("torch")
    cfg = preview.PreviewSettings(192, 192, 25)
    count = 36
    first = torch.zeros((1, count, 128))
    middle, end = first + 3, first + 6

    class Probe:
        device = "cpu"
        dtype = torch.float32

        def __init__(self):
            self.calls = []

        def __call__(self, **kwargs):
            self.calls.append({k: v.clone() for k, v in kwargs.items() if torch.is_tensor(v)})
            velocity = torch.zeros_like(kwargs["hidden_states"])
            # Conditioning tokens never become part of the decoded video.
            velocity[:, : -4 * count] = float("nan")
            return (velocity,)

    def run(guides, region=None):
        model = Probe()
        rng = torch.Generator().manual_seed(cfg.seed)
        latents = preview._sample(
            model,
            first,
            torch.zeros(1, 2, 4),
            cfg,
            (1.0, 0.4219, 0.0),
            rng,
            lambda _: None,
            references=guides,
            guide_region=region,
        )
        return model.calls, latents, rng.get_state()

    paired, pair_output, pair_state = run({24: end, 13: middle})
    single, single_output, single_state = run({24: end})
    plain, plain_output, plain_state = run({})
    cropped, crop_output, crop_state = run({24: end, 13: middle}, [0.5, 0, 1, 0.5])
    cells = [3, 4, 5, 9, 10, 11, 15, 16, 17]
    kept = cells + [count + i for i in cells] + list(range(2 * count, 6 * count))
    assert torch.equal(crop_state, pair_state)
    assert torch.equal(crop_output, pair_output)
    for whole, part in zip(paired, cropped):
        assert torch.equal(part["hidden_states"], whole["hidden_states"][:, kept])
        assert torch.equal(part["video_coords"], whole["video_coords"][:, :, kept])
        assert torch.equal(part["timestep"], whole["timestep"][:, kept])
    assert torch.equal(plain_output, pair_output) and torch.equal(single_output, pair_output)
    assert torch.equal(plain_state, pair_state) and torch.equal(plain_state, single_state)
    assert pair_output.shape == (1, 128, 4, 6, 6)
    assert torch.isfinite(pair_output).all()
    for i, step in enumerate(paired):
        x = step["hidden_states"]
        assert x.shape[1] == 6 * count
        assert 2.9 < x[:, :count].mean() < 3.1
        assert torch.equal(x[:, count : 2 * count], single[i]["hidden_states"][:, :count])
        assert torch.equal(x[:, 2 * count :], plain[i]["hidden_states"])
        coords = step["video_coords"]
        assert coords[0, 0, ::count].tolist() == pytest.approx(
            [13 / 24, 1, 0, 1 / 24, 9 / 24, 17 / 24]
        )
        assert torch.equal(coords[:, 1:, :count], coords[:, 1:, 2 * count : 3 * count])
        assert (step["timestep"][:, : 3 * count] == 0).all()
        assert (step["timestep"][:, 3 * count :] > 0).all()


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="Requires FFmpeg"
)
def test_intermediate_and_last_frame_evidence_uses_encoded_mp4(monkeypatch, tmp_path):
    np = pytest.importorskip("numpy")
    pytest.importorskip("cv2")
    config = preview.PreviewSettings(320, 192, 25)
    frames = np.empty((25, 192, 320, 3), dtype=np.uint8)
    for i, frame in enumerate(frames):
        frame[:] = (10 * i, 80, 110)

    def png(index):
        buf = io.BytesIO()
        Image.fromarray(frames[index]).save(buf, format="PNG")
        return buf.getvalue()

    region = [0.5, 0, 1, 0.75]

    def sample(*args, references, guide_region, **kwargs):
        assert guide_region == region
        assert list(references) == [12, 24]
        assert references[12].getpixel((0, 0)) == (120, 80, 110)
        return frames

    monkeypatch.setattr(cli, "_check_runtime", lambda: None)
    monkeypatch.setattr(cli, "generate_frames", sample)
    out = tmp_path / "take"
    # Deliberately give the wrong target at the end to prove the report
    # measures generated frames without compositing the supplied image.
    report = cli.render(
        png(0),
        "movement",
        out,
        config,
        tmp_path,
        "cpu",
        references={24: png(0), 12: png(12)},
        guide_region=region,
    )
    assert json.loads((out / "preview.json").read_text())["guide_region"] == region
    mid, tail = report["guidance"]
    assert mid["frame_index"] == 12 and mid["time_seconds"] == 0.5
    assert mid["comparison"]["pixel_delta"] < 0.02
    assert tail["comparison"]["boundary"] == "end"
    assert tail["comparison"]["frame_index"] == 24
    assert tail["comparison"]["pixel_delta"] > 0.28
    assert tail["comparison"]["score"] < 2.5
    assert tail["source_sha256"] == report["source_sha256"]
    for row in [mid, tail]:
        assert (
            row["keyframe_sha256"]
            == hashlib.sha256((out / row["keyframe"]).read_bytes()).hexdigest()
        )
        assert "reference_image" not in row["comparison"]
