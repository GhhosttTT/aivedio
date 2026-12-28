"""Keep FP8 preparation offline and preserve original weights."""
import json
import struct

import pytest

from scripts.prepare_wan_fp8 import prepare


def test_fp8_copy_roundtrip(tmp_path):
    torch = pytest.importorskip("torch")
    st = pytest.importorskip("safetensors.torch")
    source, target = tmp_path / "a.safetensors", tmp_path / "b.safetensors"
    original = torch.tensor([[0, 1, -2, 0.25]], dtype=torch.float16)
    st.save_file({"block": original}, str(source))
    prepare(source, target)
    assert torch.equal(st.load_file(str(source))["block"], original)
    saved = st.load_file(str(target))["block"]
    assert saved.dtype == torch.float8_e4m3fn
    assert torch.equal(saved.half(), original)
    with pytest.raises(FileExistsError):
        prepare(source, target)


@pytest.mark.parametrize("size", [1, 2])
def test_bad_weight_never_publishes(tmp_path, size):
    pytest.importorskip("torch")
    pytest.importorskip("safetensors")
    source, target = tmp_path / "src", tmp_path / "derived"
    header = json.dumps({"x": {"data_offsets": [0, 2], "shape": [1], "dtype": "F16"}}).encode()
    source.write_bytes(struct.pack("<Q", len(header)) + header + b"\xff" * size)
    with pytest.raises((EOFError, ValueError)):
        prepare(source, target)
    assert not target.exists()
