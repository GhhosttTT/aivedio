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
    result = render(tmp_path, sources(tmp_path,[]),request)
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
