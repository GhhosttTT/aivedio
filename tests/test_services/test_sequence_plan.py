from types import SimpleNamespace

import pytest

from src.services.sequence_plan import build_sequence_context, build_sequence_timeline


def _scene(number, character, visual, *, image=True, video=False):
    return SimpleNamespace(
        scene_number=number,
        character_name=character,
        visual_description=visual,
        dialogue=f"line {number}",
        audio_duration=2.0,
        image_path=f"scene_{number}.png" if image else None,
        video_path=f"scene_{number}.mp4" if video else None,
    )


def test_sequence_context_binds_adjacent_shots_and_continuity_contract():
    context = build_sequence_context(
        [
            _scene(1, "Alice", "Alice enters", video=True),
            _scene(2, "Alice", "Alice looks at the door"),
            _scene(3, "Victor", "Victor opens the door"),
        ],
        current_scene_number=2,
        sequence_id="project-7",
    )

    payload = context.as_dict()
    assert payload["sequence_id"] == "project-7"
    assert payload["previous"]["scene_number"] == 1
    assert payload["current"]["scene_number"] == 2
    assert payload["next"]["scene_number"] == 3
    assert any("motion and pacing" in item for item in payload["continuity_contract"])
    assert any("screen direction" in item for item in payload["continuity_contract"])
    assert [shot["scene_number"] for shot in payload["sequence_shots"]] == [1, 2, 3]


def test_sequence_context_rejects_missing_scene():
    with pytest.raises(ValueError, match="not present"):
        build_sequence_context([_scene(1, "Alice", "entrance")], current_scene_number=2)


def test_sequence_timeline_uses_dialogue_duration_and_stays_within_provider_limit():
    timeline = build_sequence_timeline(
        [_scene(1, "Alice", "entrance"), _scene(2, "Alice", "reaction"), _scene(3, "Victor", "door")],
        max_duration_seconds=5.0,
    )

    assert [item.scene_number for item in timeline] == [1, 2, 3]
    assert timeline[0].start_seconds == 0.0
    assert timeline[-1].end_seconds <= 5.0
    assert all(item.duration_seconds >= 1.0 for item in timeline)
    assert timeline[0].as_dict()["duration_seconds"] == timeline[0].duration_seconds


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_duration_seconds": float("inf")},
        {"default_scene_duration_seconds": float("nan")},
        {"minimum_scene_duration_seconds": float("inf")},
    ],
)
def test_sequence_timeline_rejects_non_finite_limits(kwargs):
    with pytest.raises(ValueError, match="positive"):
        build_sequence_timeline([_scene(1, "Alice", "entrance")], **kwargs)


def test_sequence_timeline_rejects_non_finite_scene_duration():
    scene = _scene(1, "Alice", "entrance")
    scene.audio_duration = float("inf")

    with pytest.raises(ValueError, match="duration must be finite"):
        build_sequence_timeline([scene])


def test_compression_respects_each_short_shot_and_preserves_the_full_budget():
    scenes = [_scene(n, "A", "reaction") for n in range(1, 5)]
    for scene, duration in zip(scenes, [0.1, 0.2, 19, 37]):
        scene.audio_duration = duration
    result = build_sequence_timeline(scenes, max_duration_seconds=5.999)
    assert [item.duration_seconds for item in result[:2]] == [1, 1]
    assert result[2].duration_seconds >= 1
    assert result[-1].end_seconds == 5.999
    assert all(a.end_seconds == b.start_seconds for a, b in zip(result, result[1:]))


def test_timeline_rounding_is_repeatable_and_cannot_underrun_a_fractional_floor():
    scenes = [_scene(n, "A", "reaction") for n in range(1, 18)]
    for index, scene in enumerate(scenes):
        scene.audio_duration = index * index / 10
    result = build_sequence_timeline(scenes, minimum_scene_duration_seconds=0.3334, max_duration_seconds=6.5678)
    assert all(item.duration_seconds >= 0.3334 for item in result)
    assert result[-1].end_seconds == 6.567
    assert result == build_sequence_timeline(reversed(scenes), minimum_scene_duration_seconds=0.3334,
                                             max_duration_seconds=6.5678)


@pytest.mark.parametrize("kwargs", [
    {"max_duration_seconds": 2.999}, {"max_duration_seconds": True},
    {"minimum_scene_duration_seconds": True}, {"default_scene_duration_seconds": False},
])
def test_infeasible_or_invalid_timeline_fails_before_generation(kwargs):
    with pytest.raises(ValueError):
        build_sequence_timeline([_scene(n, "A", "reaction") for n in range(1, 4)], **kwargs)


def test_duplicate_scene_numbers_do_not_select_arbitrary_shots():
    scenes = [_scene(1, "A", "reaction"), _scene(1, "B", "action")]
    with pytest.raises(ValueError, match="duplicate"):
        build_sequence_timeline(scenes)
    with pytest.raises(ValueError, match="duplicate"):
        build_sequence_context(scenes, 1)


@pytest.mark.parametrize("duration", [-1, True, "unknown"])
def test_invalid_audio_measurement_cannot_fall_back_to_the_default_duration(duration):
    scene = _scene(1, "A", "reaction")
    scene.audio_duration = duration
    with pytest.raises(ValueError):
        build_sequence_timeline([scene])


def test_exact_request_spreads_extra_time_without_stretching_a_final_line(tmp_path):
    scenes = [_scene(number, "A", "reaction") for number in range(1, 4)]
    for scene in scenes[:2]:
        scene.dialogue = ""
        scene.audio_duration = None
    voice = tmp_path / "line.wav"
    voice.write_bytes(b"measured")
    scenes[-1].audio_path = str(voice)
    timeline = build_sequence_timeline(scenes, max_duration_seconds=18.0, exact_duration=True)
    assert timeline[-1].end_seconds == 18
    assert 2 <= timeline[-1].duration_seconds <= 3
    assert abs(timeline[0].duration_seconds - timeline[1].duration_seconds) <= 0.001


@pytest.mark.parametrize("duration", [3.99, 6.01])
def test_exact_request_rejects_audio_that_would_be_truncated_or_stranded(tmp_path, duration):
    scenes = [_scene(number, "A", "reaction") for number in (1, 2)]
    for scene in scenes:
        path = tmp_path / f"{scene.scene_number}.wav"
        path.write_bytes(b"measured")
        scene.audio_path = str(path)
    with pytest.raises(ValueError, match="dialogue"):
        build_sequence_timeline(scenes, max_duration_seconds=duration, exact_duration=True)


def test_exact_request_uses_fractional_millisecond_remainders_deterministically():
    scenes = [_scene(n, "A", "reaction") for n in range(1, 4)]
    timeline = build_sequence_timeline(scenes, max_duration_seconds=10, exact_duration=True)
    assert [item.duration_seconds for item in timeline] == [3.334, 3.333, 3.333]
    assert timeline[-1].end_seconds == 10


def test_duration_allocator_never_loses_a_millisecond_or_breaks_a_bound():
    import random
    from src.services.sequence_plan import allocate_durations

    rng = random.Random(1229)
    for _ in range(500):
        count = rng.randint(1, 32)
        weights = [rng.randint(1, 5000) for _ in range(count)]
        floors = [rng.randint(1, 1500) for _ in range(count)]
        ceilings = [minimum + rng.randint(0, 5000) for minimum in floors]
        budget = rng.randint(sum(floors), sum(ceilings))
        durations = allocate_durations(weights, budget, floors, ceilings)
        assert sum(durations) == budget
        assert all(lo <= value <= hi for lo, value, hi in zip(floors, durations, ceilings))
