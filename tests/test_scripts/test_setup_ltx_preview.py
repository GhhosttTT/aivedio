from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
from unittest.mock import Mock

import pytest

from scripts import setup_ltx_preview as setup
from src.services.ltx_preview_assets import Asset

DATA = b"hello"
ASSET = Asset("sub/model", "test/repo", "abc", "xyz", len(DATA), hashlib.sha256(DATA).hexdigest())


def reply(data, status=200, content_range=None):
    stream = io.BytesIO(data)
    stream.status = status
    stream.headers = {"Content-Range": content_range}
    return stream


@pytest.fixture
def network(monkeypatch):
    mock = Mock(side_effect=AssertionError("Unexpected network request"))
    monkeypatch.setattr(setup.urllib.request, "urlopen", mock)
    monkeypatch.setattr(setup.time, "sleep", lambda _: None)
    monkeypatch.setattr(setup, "ASSETS", [ASSET])
    return mock


def test_offline_check_has_no_side_effects(network, tmp_path):
    root = tmp_path / "absent"
    args = ["--model-dir", str(root)]
    assert setup.main(["--check", *args]) == 1
    assert not root.exists()
    network.side_effect = [reply(DATA)]
    assert setup.main(["--download", *args]) == 0
    assert setup.main(["--check", *args]) == 0
    assert setup.main(["--download", *args]) == 0
    assert network.call_count == 1
    (root / ASSET.name).write_bytes(b"wrong")
    assert setup.main(["--check", *args]) == 1
    assert setup.main(["--download", *args]) == 1
    assert (root / ASSET.name).read_bytes() == b"wrong"


@pytest.mark.parametrize("resume", [reply(b"llo", 206, "bytes 2-4/5"), reply(DATA)])
def test_interruption_and_resume(network, tmp_path, resume):
    network.side_effect = [reply(b"he"), resume]
    setup.install(ASSET, tmp_path)
    assert network.call_args.args[0].get_header("Range") == "bytes=2-"
    assert (tmp_path / ASSET.name).read_bytes() == DATA
    assert not list(tmp_path.rglob("*.part"))


@pytest.mark.parametrize(
    "bad", [reply(b"wrong"), reply(b"hello!"), reply(DATA, 206, "bytes 1-5/6")]
)
def test_invalid_response_never_published(network, tmp_path, bad):
    network.side_effect = [bad]
    with pytest.raises(ValueError):
        setup.install(ASSET, tmp_path)
    assert not (tmp_path / ASSET.name).exists()


def test_verified_partial_can_be_published_without_network(network, tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub/model.part").write_bytes(DATA)
    setup.install(ASSET, tmp_path)
    ASSET.verify(tmp_path / ASSET.name)
    network.assert_not_called()


def test_link_to_another_file_is_never_truncated(network, tmp_path):
    (tmp_path / "sub").mkdir()
    unrelated = tmp_path / "user"
    unrelated.write_bytes(b"abc")
    (tmp_path / "sub/model.part").symlink_to(unrelated)
    with pytest.raises(ValueError):
        setup.install(ASSET, tmp_path)
    network.assert_not_called()
    assert unrelated.read_bytes() == b"abc"


def test_mirror_uses_separate_pinned_revision_and_same_digest(tmp_path, network):
    network.side_effect = [reply(DATA)]
    setup.install(ASSET, tmp_path, "modelscope")
    request = network.call_args.args[0]
    assert request.full_url == "https://modelscope.cn/models/test/repo/resolve/xyz/sub/model"
    ASSET.verify(tmp_path / ASSET.name)


def test_failed_full_download_keeps_resume_point(network, tmp_path):
    part = tmp_path / "sub/model.part"
    part.parent.mkdir()
    part.write_bytes(b"he")
    network.side_effect = [reply(b"h") for _ in range(4)]
    with pytest.raises(ConnectionError):
        setup.install(ASSET, tmp_path)
    assert part.read_bytes() == b"he"
    assert not (tmp_path / ASSET.name).exists()


def test_can_recover_after_corrupt_partial(network, tmp_path):
    network.side_effect = [reply(b"wrong"), reply(DATA)]
    with pytest.raises(ValueError, match="Quarantined"):
        setup.install(ASSET, tmp_path)
    assert next(tmp_path.rglob("*.part")).read_bytes() == b"wrong"
    setup.install(ASSET, tmp_path)
    ASSET.verify(tmp_path / ASSET.name)


def test_concurrent_installs_share_one_verified_download(network, tmp_path):
    network.side_effect = [reply(DATA)]
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: setup.install(ASSET, tmp_path), range(2)))
    assert network.call_count == 1
    ASSET.verify(tmp_path / ASSET.name)


def test_model_subdirectory_cannot_escape_root(network, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "sub").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="escapes"):
        setup.install(ASSET, root)
    network.assert_not_called()
