"""Dub a single-speaker preview locally from frames/action/dialogue TSV."""
import argparse
import csv
import json
import subprocess
import tempfile
import wave
from fractions import Fraction
from pathlib import Path


def dialogue_cues(rows, fps, total):
    start = 0
    cues = []
    for number, (frames, _, line) in enumerate(rows, 1):
        frames = int(frames)
        if frames <= 0:
            raise ValueError(f"Invalid duration for shot {number}")
        if line.strip():
            cues.append((number, round(start * 1000 / fps), float(frames / fps), line.strip()))
        start += frames
    if start != total or not cues:
        raise ValueError("Check the edit length and dialogue before dubbing")
    return cues


def dub(source, shots, model, target):
    try:
        from piper import PiperVoice
    except ModuleNotFoundError as exc:
        if exc.name != "piper":
            raise
        from piper_tts import PiperVoice

    if target.exists():
        raise FileExistsError(target)
    info = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_streams", "-of", "json", str(source)
    ]))["streams"]
    video = next(s for s in info if s["codec_type"] == "video")
    with shots.open(encoding="utf-8-sig", newline="") as stream:
        cues = dialogue_cues(csv.reader(stream, delimiter="\t"),
                             Fraction(video["avg_frame_rate"]), int(video["nb_frames"]))
    voice = PiperVoice.load(str(model))
    args = ["ffmpeg", "-v", "error", "-n", "-i", str(source)]
    inputs = ["[0:a:0]"] if any(s["codec_type"] == "audio" for s in info) else []
    filters = []
    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
        for index, (shot, offset, duration, line) in enumerate(cues, 1):
            wav = Path(folder) / f"{shot}.wav"
            with wave.open(str(wav), "wb") as out:
                voice.synthesize_wav(line, out)
            with wave.open(str(wav)) as audio:
                seconds = audio.getnframes() / audio.getframerate()
                if seconds < 0.15 or not any(audio.readframes(audio.getnframes())):
                    raise ValueError(f"Empty speech for shot {shot}")
            tempo = max(1, seconds / max(0.01, duration - 0.2))
            if tempo > 1.5:
                raise ValueError(f"Extend shot {shot} for {seconds:.2f}s of speech")
            print(f"Shot {shot}: {offset + 100}ms, {seconds:.2f}s, {tempo:.2f}x")
            args.extend(["-i", str(wav)])
            filters.append(f"[{index}:a]atempo={tempo},adelay={offset + 100}:all=1[v{index}]")
            inputs.append(f"[v{index}]")
        filters.append("".join(inputs) + f"amix=inputs={len(inputs)}:normalize=0,"
                       f"alimiter=limit=0.95:level=false:latency=true,apad,atrim=end={float(video['duration'])}[out]")
        output = Path(folder) / "dub.mp4"
        subprocess.run(args + ["-filter_complex", ";".join(filters), "-map", "0:v:0", "-map", "[out]",
                               "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
                               str(output)], check=True)
        output.rename(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "shots", "model", "target"):
        parser.add_argument(name, type=Path)
    dub(**vars(parser.parse_args()))
