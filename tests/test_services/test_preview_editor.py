import json
import shutil
import subprocess
import pytest
from src.services.preview_editor import Beat, Cut, attach_edits, clip_frames, render, sources


def test_trim_uses_frame_boundaries():
    assert clip_frames(Beat(take="a",start=.4,seconds=1.2), 2, 1) == 30
    assert clip_frames(Beat(take="a",start=.4), 2, 1) == 40
    with pytest.raises(ValueError,match="第 3 镜"):
        clip_frames(Beat(take="a",start=.4,seconds=2), 2, 3)


def test_no_foreign_take_or_empty_cut(tmp_path):
    with pytest.raises(ValueError):
        Cut(title="a",shots=[])
    with pytest.raises(ValueError, match="失效"):
        render(tmp_path, [], Cut(title="a", shots=[Beat(take="../file.mp4")]))
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),reason="ffmpeg required")
def test_silent_cut_round_trip(tmp_path):
    takes = tmp_path / "takes"
    takes.mkdir()
    subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=d=1:size=320x576:rate=25",
                    "-c:v","libx264",str(takes/"take.mp4")],check=True)
    request = Cut(title="重剪", shots=[Beat(take="take.mp4",start=.2,seconds=.6),
                                      Beat(take="take.mp4",voice="silent",line="不要签。")])
    available = sources(tmp_path, [])
    available[0]["number"] = 2
    result = render(tmp_path, available, request, expected_scenes=[1, 2, 3])
    note = json.loads((tmp_path/"reels.json").read_text("utf8"))[0]["note"]
    assert "覆盖 1/3 镜" in note and "缺镜 1、3" in note
    assert "最小素材 320×576" in note and "导出 720×1280" in note
    clips = [{"path":result}]
    attach_edits(clips)
    assert clips[0]["edit"] == request.model_dump()
    assert json.loads((tmp_path/"reels.json").read_text("utf8"))[0]["chapters"][1]["seconds"] == .6


def test_subtitle_lines_keep_punctuation_on_the_same_line():
    from src.services.preview_editor import subtitle_lines
    assert subtitle_lines("还有四天。你拿什么证明值得等？") == "还有四天。\n你拿什么证明值得等？"
    assert subtitle_lines("先暂停全量。这张单我不能签。") == "先暂停全量。这张单我不能签。"
    text = "一" * 14 + "？"
    assert all(len(line) >= 7 for line in subtitle_lines(text).splitlines())


def test_replaced_trial_is_not_rendered_or_published(tmp_path, monkeypatch):
    from src.services.generation_review import file_hash
    from src.services import preview_editor

    path = tmp_path / "scene.mp4"
    path.write_bytes(b"before")
    take = {"take": "scene/scene.mp4", "video_sha256": file_hash(path), "path": str(path)}
    path.write_bytes(b"after!")
    monkeypatch.setattr(preview_editor, "run", lambda *_: pytest.fail("must stop before FFmpeg"))
    with pytest.raises(ValueError, match="素材已变更"):
        render(tmp_path, [take], Cut(title="测试", shots=[Beat(take=take["take"])]))
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_bytes() == b"after!"
