"""Auditable quality checks for generated SRT subtitle timelines."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


_TIMING_RE = re.compile(
    r"^(?P<start>\d{2}:\d{2}:\d{2}[,.]\d{3})\s+-->\s+"
    r"(?P<end>\d{2}:\d{2}:\d{2}[,.]\d{3})$"
)


@dataclass(frozen=True)
class SubtitleCue:
    index: int
    start_ms: int
    end_ms: int
    text: str


def parse_srt(content: str) -> tuple[list[SubtitleCue], list[dict[str, Any]]]:
    """Parse once by cue position. A numeric line in the body is dialogue."""
    cues, issues = [], []
    normalized = (content or "").removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    for index, block in enumerate(re.split(r"\n[ \t]*\n(?:[ \t]*\n)*", normalized.strip()), 1):
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        if not lines:
            continue
        if lines[0].isdecimal():
            lines.pop(0)
        if len(lines) < 2 or any(_TIMING_RE.fullmatch(line) for line in lines[1:]):
            issues.append({"code": "invalid_entry", "entry": index, "message": "missing text or cue separator"})
            continue
        timing = _TIMING_RE.fullmatch(lines[0])
        if not timing:
            issues.append({"code": "invalid_timing", "entry": index, "message": lines[0]})
            continue
        try:
            start, end = (_parse_time_ms(timing.group(key)) for key in ("start", "end"))
        except ValueError:
            issues.append({"code": "invalid_timing", "entry": index, "message": lines[0]})
            continue
        if end <= start:
            issues.append({"code": "non_positive_duration", "entry": index})
            continue
        if cues and start < cues[-1].end_ms:
            issues.append({"code": "overlap", "entry": index})
        cues.append(SubtitleCue(index, start, end, "\n".join(lines[1:])))
    if not cues:
        issues.append({"code": "empty_timeline", "message": "no valid subtitle entries"})
    return cues, issues


def matches_dialogue(cues: list[SubtitleCue], dialogue: str) -> bool:
    return bool(cues) and _normalized(dialogue) == _normalized("".join(cue.text for cue in cues))


def reading_units_per_second(cue: SubtitleCue) -> float:
    units = sum(1.0 if "\u3400" <= char <= "\u9fff" else 0.5 for char in cue.text if not char.isspace())
    return units * 1000 / (cue.end_ms - cue.start_ms)


def cue_readable(cue: SubtitleCue, max_units: float) -> bool:
    speed = _reading_speed(cue.text, (cue.end_ms - cue.start_ms) / 1000)
    limit = 12.0 if speed["kind"] == "cjk" else 4.5
    return speed["value"] <= limit and reading_units_per_second(cue) <= max_units


def format_srt_ms(total: int) -> str:
    hours, remainder = divmod(total, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, milliseconds = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{milliseconds:03d}"


def assess_subtitle_timeline(
    content: str,
    expected_text: str | None = None,
    *,
    max_cjk_chars_per_second: float = 12.0,
    max_latin_words_per_second: float = 4.5,
) -> dict[str, Any]:
    """Validate SRT structure, timing, overlap, reading speed, and text coverage."""
    cues, issues = parse_srt(content)
    entries: list[dict[str, Any]] = []
    for cue in cues:
        index = cue.index
        start, end = cue.start_ms / 1000, cue.end_ms / 1000
        text = cue.text.replace("\n", " ")
        reading_speed = _reading_speed(text, end - start)
        if reading_speed["kind"] == "cjk" and reading_speed["value"] > max_cjk_chars_per_second:
            issues.append({"code": "reading_speed", "entry": index, "value": reading_speed["value"]})
        if reading_speed["kind"] == "latin" and reading_speed["value"] > max_latin_words_per_second:
            issues.append({"code": "reading_speed", "entry": index, "value": reading_speed["value"]})
        entries.append({
            "index": index,
            "start": round(start, 3),
            "end": round(end, 3),
            "duration": round(end - start, 3),
            "text": text,
            "reading_speed": reading_speed,
        })

    if expected_text and not matches_dialogue(cues, expected_text):
        issues.append({"code": "text_coverage", "message": "subtitle text does not cover expected dialogue"})

    total_duration = entries[-1]["end"] if entries else 0.0
    return {
        "schema_version": 1,
        "status": "passed" if not issues else "needs_review",
        "entry_count": len(entries),
        "total_duration_seconds": total_duration,
        "entries": entries,
        "issues": issues,
    }


def _parse_time_ms(value: str) -> int:
    hours, minutes, seconds, millis = map(int, re.split(r"[:,.]", value))
    if minutes >= 60 or seconds >= 60:
        raise ValueError(f"invalid SRT timecode: {value}")
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis


def _normalized(text: str) -> str:
    # Decimal points carry meaning in amounts, codes and dates.
    text = re.sub(r"(?<=\d)[.．](?=\d)", "·", text or "")
    return re.sub(r"[\s,，.。!！?？:：;；\"'“”‘’、…-]+", "", text or "").lower()


def _reading_speed(text: str, duration: float) -> dict[str, Any]:
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    if cjk:
        return {"kind": "cjk", "value": round(cjk / duration, 3), "unit": "chars_per_second"}
    words = len(re.findall(r"[A-Za-z0-9']+", text))
    return {"kind": "latin", "value": round(words / duration, 3), "unit": "words_per_second"}
