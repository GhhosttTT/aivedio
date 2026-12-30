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
    saved = Cut.model_validate(clips[0]["edit"])
    from src.services.generation_review import file_hash
    expected = file_hash(takes / "take.mp4")
    assert [shot.video_sha256 for shot in saved.shots] == [expected, expected]
    assert saved.model_dump(exclude={"shots": {"__all__": {"video_sha256"}}}) == request.model_dump(
        exclude={"shots": {"__all__": {"video_sha256"}}}
    )
    (takes / "take.mp4").write_bytes(b"replaced after the first edit")
    with pytest.raises(ValueError, match="第 1 镜素材已变更"):
        render(tmp_path, sources(tmp_path, []), saved)
    assert len(list(tmp_path.glob("edit-*.mp4"))) == 1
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


def test_imports_are_bound_to_the_bytes_seen_when_the_editor_opens(tmp_path, monkeypatch):
    from src.services.generation_review import file_hash
    from src.services import preview_editor

    folder = tmp_path / "takes"
    folder.mkdir()
    path = folder / "clip.mp4"
    path.write_bytes(b"first take")
    seen = sources(tmp_path, [])[0]
    assert seen["video_sha256"] == file_hash(path)
    request = Cut(title="对话", shots=[Beat(take=seen["take"], video_sha256=seen["video_sha256"])])
    path.write_bytes(b"replaced")
    monkeypatch.setattr(preview_editor, "run", lambda *_: pytest.fail("must stop before FFmpeg"))
    with pytest.raises(ValueError, match="素材已变更"):
        render(tmp_path, sources(tmp_path, []), request)
    assert path.read_bytes() == b"replaced"
    assert not (tmp_path / "reels.json").exists()


def test_repeated_selection_checks_every_requested_digest(tmp_path, monkeypatch):
    from src.services.generation_review import file_hash
    from src.services import preview_editor

    path = tmp_path / "clip.mp4"
    path.write_bytes(b"first take")
    row = {"take": "scene/clip.mp4", "path": str(path), "video_sha256": file_hash(path)}
    cut = Cut(title="对话", shots=[Beat(take=row["take"], video_sha256=file_hash(path)),
                                 Beat(take=row["take"], video_sha256="0" * 64)])
    monkeypatch.setattr(preview_editor, "run", lambda *_: b'{"streams":[{"duration":1,"width":32,"height":32}]}')
    with pytest.raises(ValueError, match="第 2 镜素材已变更"):
        render(tmp_path, [row], cut)


@pytest.mark.parametrize("fail_at", ["index", "video"])
def test_failed_publication_keeps_old_reels_and_removes_new_pair(tmp_path, monkeypatch, fail_at):
    from pathlib import Path
    from src.services import preview_editor

    folder = tmp_path / "takes"
    folder.mkdir()
    (folder / "clip.mp4").write_bytes(b"first take")
    index = tmp_path / "reels.json"
    index.write_bytes(b'[{"file":"older.mp4"}]')
    old_video = tmp_path / "older.mp4"
    old_video.write_bytes(b"old")
    cut = Cut(title="对话", shots=[Beat(take="clip.mp4", voice="silent")])

    def fake_run(args, cwd):
        if args[0] == "ffprobe":
            if args[-1] == "final.mp4":
                return b'{"streams":[{"codec_type":"video","nb_frames":25},{"codec_type":"audio","duration":1}]}'
            return b'{"streams":[{"duration":1,"width":32,"height":32}]}'
        if args[-1] == "final.mp4":
            (cwd / "final.mp4").write_bytes(b"new")
        return b""

    write = preview_editor.write_json_atomic

    def fail_index(path, payload):
        if path == index and fail_at == "index":
            raise OSError("index full")
        return write(path, payload)

    monkeypatch.setattr(preview_editor, "run", fake_run)
    monkeypatch.setattr(preview_editor, "write_json_atomic", fail_index)
    if fail_at == "video":
        for method in ("rename", "replace"):
            def fail_video(src, dest, original=getattr(Path, method)):
                if src.name == "final.mp4":
                    raise OSError("video full")
                return original(src, dest)
            monkeypatch.setattr(Path, method, fail_video)
    with pytest.raises((RuntimeError, OSError), match=fail_at + " full"):
        render(tmp_path, sources(tmp_path, []), cut)
    assert index.read_bytes() == b'[{"file":"older.mp4"}]'
    assert old_video.read_bytes() == b"old"
    assert not list(tmp_path.glob("edit-*"))


@pytest.mark.parametrize("change", ["video", "cut", "missing"])
def test_catalog_rejects_mismatched_reels_without_hiding_the_video(tmp_path, change):
    from src.services.generation_review import file_hash
    from src.services.local_previews import preview_catalog

    folder = tmp_path / "previews"
    folder.mkdir()
    video = folder / ("edit-" + "c" * 32 + ".mp4")
    sidecar = video.with_suffix(".mp4.json")
    video.write_bytes(b"original export")
    sidecar.write_text(Cut(title="旧作", shots=[Beat(take="take.mp4")]).model_dump_json())
    entry = {"file": video.name, "chapters": [{"title": "镜头", "seconds": 0}],
             "video_sha256": file_hash(video), "cut_sha256": file_hash(sidecar)}
    (folder / "reels.json").write_text(json.dumps([entry]))

    def catalog():
        clips = preview_catalog(tmp_path, {})
        attach_edits(clips)
        assert len(clips) == 1
        return clips[0]

    assert catalog()["edit"]["title"] == "旧作"
    if change == "video":
        video.write_bytes(b"some other reel")
    elif change == "cut":
        sidecar.write_text(Cut(title="新作", shots=[Beat(take="take.mp4")]).model_dump_json())
    else:
        sidecar.unlink()
    changed = catalog()
    assert "edit" not in changed and "chapters" not in changed
    assert "暂停重新剪辑" in changed["note"]
    assert changed["path"] == str(video)
