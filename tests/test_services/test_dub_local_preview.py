from fractions import Fraction

import pytest

from scripts.dub_local_preview import dialogue_cues


def test_dialogue_uses_source_frames_including_silent_shots():
    rows = [("221", "开场", ""), ("78", "访谈", "原话"), ("54", "记录", " "), ("63", "共享", "证据")]
    assert dialogue_cues(rows, Fraction(25), 416) == [
        (2, 8840, 3.12, "原话"), (4, 14120, 2.52, "证据")
    ]


@pytest.mark.parametrize("frames,line", [("0", "台词"), ("25", ""), ("24", "台词")])
def test_rejects_invalid_or_stale_edit(frames, line):
    with pytest.raises(ValueError):
        dialogue_cues([(frames, "访谈", line)], Fraction(25), 25)
