"""Offline, project-scoped editing of generated takes. No production status changes."""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import uuid
import wave
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from src.services.generation_review import file_hash
from src.utils.atomic_json import json_update_lock, write_json_atomic
from src.utils.media_publication import publish_artifacts

BASE = Path(__file__).resolve().parents[2]
VOICE = BASE / "models/local-narration/zh_CN-huayan-medium.onnx"
PYTHON = BASE / ".venv-narration" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
RENDER = threading.Lock()


class Beat(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    take: str = Field(min_length=1, max_length=120)
    video_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    start: float = Field(default=0, ge=0, le=30)
    seconds: float | None = Field(default=None, ge=.4, le=30)
    line: str = Field(default="", max_length=48, pattern=r"^[^{}\\\r\n]*$")
    voice: str = Field(default="natural", pattern="^(natural|low|silent)$")


class Cut(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    title: str = Field(min_length=1, max_length=50)
    shots: list[Beat] = Field(min_length=1, max_length=30)


def sources(folder, clips):
    if folder.resolve() != folder:
        return []
    rows = []
    takes = folder / "takes"
    if takes.is_dir() and takes.resolve() == takes:
        for path in sorted(takes.glob("*.mp4"))[:80]:
            if path.resolve() == path and path.is_file() and re.fullmatch(r"[\w-]{1,90}\.mp4", path.name):
                try:
                    digest = file_hash(path)
                except OSError:
                    continue
                rows.append({"take": path.name, "title": path.stem, "path": str(path), "video_sha256": digest})
    for clip in clips:
        path = Path(clip["path"])
        if path.parent == folder and re.fullmatch(r"scene_\d+_[\da-fA-F-]{36}\.mp4", path.name):
            rows.append({"take": "scene/" + path.name, "title": clip["title"], "path": str(path)})
    return rows


def attach_edits(clips):
    for clip in clips:
        path = Path(clip["path"])
        if not re.fullmatch(r"edit-[a-f0-9]{32}\.mp4", path.name):
            continue
        sidecar = path.with_suffix(".mp4.json")
        clip.pop("edit", None)
        try:
            if sidecar.resolve() != sidecar or sidecar.stat().st_size > 64000:
                raise ValueError("Invalid edit metadata")
            data = sidecar.read_bytes()
            if "cut_sha256" in clip and (
                hashlib.sha256(data).hexdigest() != clip["cut_sha256"]
                or file_hash(path) != clip.get("video_sha256")
            ):
                raise ValueError("Edit no longer matches its reel")
            clip["edit"] = Cut.model_validate_json(data).model_dump()
        except (OSError, ValueError, RuntimeError):
            if "cut_sha256" in clip:
                clip["note"] = "剪辑记录或视频已变更，已暂停重新剪辑"
                clip.pop("chapters", None)
                clip.pop("video_sha256", None)


def clip_frames(shot, length, number):
    available = round(length * 25) - round(shot.start * 25)
    count = round(shot.seconds * 25) if shot.seconds is not None else available
    if count < 10 or count > available:
        raise ValueError(f"第 {number} 镜裁剪超出素材范围（原长 {length:.2f} 秒），请至少保留 0.4 秒")
    return count


def run(args, cwd):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, timeout=180).stdout


def speak(lines, work):
    try:
        from piper import PiperVoice
    except ModuleNotFoundError as exc:
        if exc.name != "piper":
            raise
        from piper_tts import PiperVoice
    model = PiperVoice.load(str(VOICE))
    for i, text in enumerate(lines):
        if text:
            with wave.open(str(work / f"{i}.wav"), "wb") as stream:
                model.synthesize_wav(text, stream)


def subtitle_lines(text: str, width: int = 14) -> str:
    """Prefer clauses and balance lines without stranding closing punctuation."""
    punctuation = "，。！？、；：…,.!?;:）】」』”’"
    lines = []
    while len(text) > width:
        target = len(text) / ((len(text) + width - 1) // width)
        options = [i for i in range(1, width + 1) if text[i] not in punctuation]
        clauses = [i for i in options if text[i - 1] in punctuation and min(i, len(text)-i) >= 4]
        cut = min(clauses or options or [width], key=lambda i: abs(i-target))
        lines.append(text[:cut])
        text = text[cut:]
    return "\n".join([*lines, text])


def render(folder, takes, cut, *, expected_scenes=()):
    files = {row["take"]: Path(row["path"]) for row in takes}
    hashes = {row["take"]: row.get("video_sha256") for row in takes}
    selected = {shot.take for shot in cut.shots}
    covered = {row.get("number") for row in takes if row["take"] in selected}
    expected = set(expected_scenes)
    missing = sorted(expected - covered)
    dimensions = set()
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        work = Path(temp)
        lengths = []
        # Check and render the very same bytes, even if the original path is replaced
        # during a long edit. Copy each distinct take once into the private work dir.
        snapshots = {}
        for i, shot in enumerate(cut.shots, 1):
            path = files.get(shot.take)
            if not path or path.resolve() != path or not path.is_file() or not path.is_relative_to(folder):
                raise ValueError(f"第 {i} 镜素材已失效，请重新选择")
            digest = hashes[shot.take] or file_hash(path)
            if shot.video_sha256 is not None and shot.video_sha256 != digest:
                raise ValueError(f"第 {i} 镜素材已变更，请刷新后重新选择")
            if shot.take not in snapshots:
                import shutil

                hashes[shot.take] = digest
                snapshot = work / f"input-{i}.mp4"
                shutil.copyfile(path, snapshot)
                if file_hash(snapshot) != digest:
                    raise ValueError(f"第 {i} 镜素材已变更，请刷新后重新选择")
                snapshots[shot.take] = snapshot
            path = snapshots[shot.take]
            raw = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                       "stream=duration,width,height", "-of", "json", str(path)], work)
            streams = json.loads(raw).get("streams", [])
            if not streams:
                raise ValueError(f"第 {i} 镜没有视频轨道")
            stream = streams[0]
            duration = float(stream.get("duration", 0))
            if not 0.4 <= duration <= 30:
                raise ValueError(f"第 {i} 镜时长无效或超过 30 秒")
            dimensions.add((int(stream["width"]), int(stream["height"])))
            lengths.append(clip_frames(shot, duration, i))
        if sum(lengths) > 4500:
            raise ValueError("试拍合计最多 180 秒")
        from src.services.local_previews import TrialVideoRejected, validate_trial_video
        checked = set()
        for i, (shot, n) in enumerate(zip(cut.shots, lengths), 1):
            key = (shot.take, round(shot.start * 25), n)
            if not shot.take.startswith("scene/") or key in checked:
                continue
            try:
                validate_trial_video(snapshots[shot.take], start=key[1]/25, seconds=n/25)
            except TrialVideoRejected as exc:
                raise ValueError(f"第 {i} 镜：{exc}") from exc
            checked.add(key)
        lines = [s.line if s.voice != "silent" else "" for s in cut.shots]
        if any(lines):
            if not PYTHON.exists() or not VOICE.exists():
                raise ValueError("缺少本地配音模型，可改用仅字幕")
            (work / "lines.json").write_text(json.dumps(lines), encoding="utf8")
            run([str(PYTHON), "-m", "src.services.preview_editor", str(work)], BASE)
        chapters, offset = [], 0
        for i, (shot, n) in enumerate(zip(cut.shots, lengths)):
            args = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-ss", str(round(shot.start*25)/25),
                    "-t", str(n/25), "-i", str(snapshots[shot.take])]
            if lines[i]:
                with wave.open(str(work / f"{i}.wav")) as audio:
                    duration = audio.getnframes()/audio.getframerate()
                    if duration < .15 or not any(audio.readframes(audio.getnframes())):
                        raise ValueError(f"第 {i+1} 镜配音为空")
                tempo = max(.93, duration/(n/25-.18))
                if tempo > 1.28:
                    raise ValueError(f"第 {i+1} 镜对白过长，请缩短台词或换长镜头")
                pitch = 0.69 if shot.voice == "low" else 1
                args += ["-i", f"{i}.wav"]
                audio_filter = f"rubberband=pitch={pitch}:tempo={tempo},volume=0.72,adelay=80:all=1,apad"
            else:
                args += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono"]
                audio_filter = "anull"
            vf = ("fps=25,tpad=stop_mode=clone:stop_duration=0.08,scale=720:1280:force_original_aspect_ratio=decrease:force_divisible_by=2,"
                  "pad=720:1280:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p")
            if shot.line:
                text = subtitle_lines(shot.line)
                (work/"line.srt").write_text("1\n00:00:00,000 --> 00:00:31,000\n"+text+"\n", encoding="utf8")
                vf += ",subtitles=line.srt:force_style='FontName=Microsoft YaHei,FontSize=12,Bold=1,Outline=0.6,MarginV=34,MarginL=4,MarginR=4'"
            run(args+["-map","0:v:0","-map","1:a:0","-vf",vf,"-af",audio_filter,"-t",str(n/25),
                      "-ar","48000","-ac","1","-c:a","pcm_s16le","-c:v","libx264","-threads","3",
                      "-preset","veryfast","-crf","16",f"{i}.mkv"],work)
            chapters.append({"title": f"{i+1} " + (shot.line[:10] or "无对白"), "seconds": offset/25})
            offset += n
        (work/"list.txt").write_text("".join(f"file '{i}.mkv'\n" for i in range(len(lengths))), encoding="ascii")
        run(["ffmpeg","-nostdin","-v","error","-f","concat","-i","list.txt","-c:v","copy","-c:a","aac",
             "-b:a","160k","-movflags","+faststart","final.mp4"],work)
        run(["ffmpeg","-v","error","-xerror","-i","final.mp4","-f","null","-"],work)
        streams = json.loads(run(["ffprobe","-v","error","-show_entries","stream=codec_type,nb_frames,duration",
                                  "-of","json","final.mp4"],work))["streams"]
        tracks = {s["codec_type"]:s for s in streams}
        if (int(tracks.get("video",{}).get("nb_frames",0)) != offset
                or abs(float(tracks.get("audio",{}).get("duration",0))-offset/25) > .05):
            raise ValueError("导出时长与分镜不一致，未保存副本")
        name = "edit-" + uuid.uuid4().hex + ".mp4"
        notes = [f"{offset/25:.2f} 秒", f"{len(lengths)} 段", "内部试拍"]
        if expected:
            notes.append(f"覆盖 {len(expected)-len(missing)}/{len(expected)} 镜")
        if any(lines):
            notes.append(f"{sum(map(bool, lines))} 句画外配音（未同步口型）")
        width, height = min(dimensions, key=lambda pair: pair[0]*pair[1])
        notes.append(f"最小素材 {width}×{height}，导出 720×1280")
        if missing:
            notes.append("缺镜 " + "、".join(map(str, missing)))
        entry = {"file":name, "title":cut.title, "chapters":chapters, "note":" · ".join(notes)}
        index = folder/"reels.json"
        with json_update_lock(index):
            if index.resolve() != index:
                raise ValueError("试拍目录异常")
            items = json.loads(index.read_text("utf8")) if index.exists() else []
            # Bind even legacy requests to the exact snapshots used for this export.
            saved = cut.model_dump()
            for shot in saved["shots"]:
                shot["video_sha256"] = hashes[shot["take"]]
            staged_cut = work / "cut.json"
            write_json_atomic(staged_cut, saved)
            entry["video_sha256"] = file_hash(work / "final.mp4")
            entry["cut_sha256"] = file_hash(staged_cut)
            if (not isinstance(items, list) or len(items) >= 50
                    or len(json.dumps([entry] + items, ensure_ascii=False, indent=2).encode()) > 255000):
                raise ValueError("试拍目录已满，原片已保留")
            video, sidecar = folder / name, folder / (name + ".json")
            if any(path.exists() or path.is_symlink() for path in (video, sidecar)):
                raise ValueError("副本文件名冲突，请重试")
            publish_artifacts(
                [(staged_cut, sidecar), (work / "final.mp4", video)],
                finalize=lambda: write_json_atomic(index, [entry] + items),
                description="preview edit",
            )
        return str(folder/name)


if __name__ == "__main__":
    directory = Path(sys.argv[1])
    speak(json.loads((directory/"lines.json").read_text("utf8")), directory)
