"""Exercise the sequence task using local files without calling a provider."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.tasks import video_tasks as tasks


_single_task_run = tasks.generate_video_task.run


@pytest.fixture
def sequence(tmp_path, monkeypatch):
    scenes = []
    for number, name in enumerate(("Alice", "Bob"), start=1):
        image = tmp_path / f"{name}.png"
        image.write_bytes(name.encode())
        video = tmp_path / f"shot-{number}.mp4"
        video.write_bytes(f"original-{name}".encode())
        scenes.append(SimpleNamespace(
            id=number, scene_number=number, project_id=7, character_name=name,
            video_path=str(video), image_path=str(image), audio_duration=None, audio_path=None,
            visual_description=f"close-up of {name}", image_prompt=f"close-up of {name}",
            dialogue="你好", shot_spec={"shot_role": "dialogue_reaction"},
        ))

    db = Mock()
    query = db.query.return_value.filter.return_value
    query.order_by.return_value.all.return_value = scenes
    query.first.side_effect = lambda: next(
        (s for s in scenes if s.id == db.query.return_value.filter.call_args.args[0].right.value), None,
    )
    monkeypatch.setattr(tasks, "get_db", lambda: iter([db]))
    monkeypatch.setattr("src.utils.storage.storage_manager.get_project_path", lambda *_: tmp_path)
    monkeypatch.setattr(tasks, "get_scene_video_path", lambda _project, scene: str(tmp_path / f"shot-{scene}.mp4"))
    monkeypatch.setattr(tasks.generate_sequence_video_task, "update_state", Mock())
    monkeypatch.setattr(tasks, "_scene_end_frame_path", lambda *_: str(tmp_path / "end.png"))
    monkeypatch.setattr(tasks, "video_candidate_metrics", lambda *_: {
        "status": "available", "duration_seconds": 2.0, "technical_score": 5,
        "sampled_frames": 8, "temporal_sample_evidence": "sufficient",
    })
    monkeypatch.setattr(tasks, "video_start_frame_reference_metrics", lambda *_: {"status": "available", "score": 5})
    monkeypatch.setattr(tasks, "video_boundary_continuity", lambda *_: {
        "status": "available", "severe_transition_count": 0, "geometry_mismatch_count": 0,
    })
    monkeypatch.setattr(tasks, "_extract_video_last_frame", lambda *_: None)
    monkeypatch.setattr(tasks.settings, "GENERATION_REQUIRE_VIDEO_REVIEW", False)
    monkeypatch.setattr(tasks.settings, "FACE_IDENTITY_AUDIT_ENABLED", False)

    def generate(*args, output_path, **kwargs):
        Path(output_path).write_bytes(b"new combined sequence")
        return {"video_path": output_path}

    def split(source, segments, paths):
        for segment, path in zip(segments, paths):
            path.write_bytes(f"new-{segment.scene_number}".encode())

    generate = Mock(side_effect=generate)
    monkeypatch.setattr(tasks.generate_video_task, "run", generate)
    monkeypatch.setattr(tasks, "split_sequence_video", split)

    def run(**kwargs):
        return tasks.generate_sequence_video_task.run([1, 2], 7, 42, sequence_duration_seconds=4, **kwargs)

    return SimpleNamespace(scenes=scenes, db=db, run=run, generate=generate, root=tmp_path)


def test_cleanup_cannot_delete_neighbouring_shots_or_pending_evidence(sequence):
    root = sequence.root
    neighbours = [
        root / "sequence_420.mp4", root / "sequence_42-edited.mp4", root / "sequence_42.notes.txt",
        root / "sequence_42.candidate_03.provider.pending.json",
        root / ".shot-2.sequence-42.part.manual.mp4",
    ]
    for neighbour in neighbours:
        neighbour.write_bytes(b"unrelated data")
    assert sequence.run()["status"] == "completed"
    assert all(path.is_file() and path.read_bytes() == b"unrelated data" for path in neighbours)
    assert not (root / "sequence_42.mp4").exists()
    assert (root / "shot-2.mp4").read_bytes() == b"new-2"


def test_failed_generation_preserves_previous_sequence_source(sequence):
    previous = sequence.root / "sequence_42.mp4"
    previous.write_bytes(b"previous source")
    sequence.generate.side_effect = RuntimeError("offline")
    with pytest.raises(RuntimeError, match="offline"):
        sequence.run()
    assert previous.read_bytes() == b"previous source"


def test_keep_explicit_sequence_output_and_manifest(sequence):
    destination = sequence.root / "directors-cut.mp4"
    sequence.run(sequence_output_path=str(destination))
    assert destination.read_bytes() == b"new combined sequence"
    manifest = json.loads(destination.with_suffix(".sequence.json").read_text())
    assert manifest["status"] == "completed"


def test_prevent_sequence_source_colliding_with_published_shots(sequence):
    previous = Path(sequence.scenes[1].video_path)
    with pytest.raises(ValueError, match="sequence source"):
        sequence.run(sequence_output_path=str(previous))
    sequence.generate.assert_not_called()
    assert previous.read_bytes() == b"original-Bob"


def _bind_cast(monkeypatch):
    monkeypatch.setattr(tasks.settings, "FACE_IDENTITY_AUDIT_ENABLED", True)
    monkeypatch.setattr(tasks, "_reference_for_scene", lambda scene, *_: f"{scene.character_name}.png")
    monkeypatch.setattr(tasks, "_scene_review_payload", lambda scene, *_: {
        "visible_characters": [{"name": scene.character_name}],
        "story_contract": {"speaker": scene.character_name}, "dialogue": scene.dialogue,
    })


def test_identity_failure_in_second_segment_preserves_all_published_shots(sequence, monkeypatch):
    _bind_cast(monkeypatch)
    checks = []

    def audit(path, reference):
        checks.append((Path(path).read_bytes(), reference))
        if reference == "Bob.png":
            return {"status": "needs_review", "error": "Bob identity mismatch"}
        return {"status": "passed"}

    monkeypatch.setattr(tasks, "audit_video_identity", audit)
    with pytest.raises(tasks.ReviewError, match="scene 2.*Bob identity mismatch"):
        sequence.run()
    assert checks == [(b"new-1", "Alice.png"), (b"new-2", "Bob.png")]
    assert [Path(s.video_path).read_bytes() for s in sequence.scenes] == [b"original-Alice", b"original-Bob"]
    assert not list(sequence.root.glob("*.part.mp4"))
    manifest = json.loads((sequence.root / "sequence_42.sequence.json").read_text())
    assert manifest["status"] == "failed"
    assert manifest["error_type"] == "ReviewError"
    assert not list(sequence.root.glob("*.sequence.sequence.json"))


def test_each_segment_has_its_own_plan_for_full_review(sequence, monkeypatch):
    _bind_cast(monkeypatch)
    monkeypatch.setattr(tasks.settings, "GENERATION_REQUIRE_VIDEO_REVIEW", True)
    review = Mock(return_value={"status": "passed"})
    monkeypatch.setattr(tasks, "_review_final_video_after_postprocess", review)
    sequence.scenes[1].shot_spec = {"shot_role": "emotion_reaction"}
    assert sequence.run()["status"] == "completed"
    assert [call.kwargs["reference"] for call in review.call_args_list] == ["Alice.png", "Bob.png"]
    plans = [call.kwargs["shot_plan"] for call in review.call_args_list]
    assert [plan.shot_role for plan in plans] == ["dialogue_reaction", "emotion_reaction"]
    assert all(plan.visible_character_count == 1 for plan in plans)
    assert all(plan.target_duration_seconds == 2 for plan in plans)


def test_segment_metadata_matches_the_published_video_and_its_shot_contract(sequence):
    source = sequence.root / "sequence_42.mp4"
    metadata = {
        "video_sha256": "a" * 64, "request_contract_hash": "original",
        "request_contract": {
            "contract_hash": "original", "duration_seconds": 4,
            "sequence_shot_contracts": [
                {"scene_number": i, "scene_contract_hash": f"shot-{i}"} for i in (1, 2)
            ],
        },
    }
    source.with_suffix(".provider.json").write_text(json.dumps(metadata))
    assert sequence.run()["status"] == "completed"
    for scene in sequence.scenes:
        path = Path(scene.video_path)
        quality = json.loads(path.with_suffix(".quality.json").read_text())
        provider = json.loads(path.with_suffix(".provider.json").read_text())
        assert quality["selected_provider_metadata"] == provider
        assert provider["video_sha256"] == quality["video_sha256"] == tasks.file_hash(path)
        contract = provider["request_contract"]
        assert provider["request_contract_hash"] == contract["contract_hash"] != "original"
        assert contract["sequence_segment_scene_number"] == scene.scene_number
        assert contract["spatial_asset_pack"]["scene_contract_hash"] == f"shot-{scene.scene_number}"
        assert contract["duration_seconds"] == 2


def test_combined_source_uses_selected_shots_without_publishing_as_first_shot(sequence, monkeypatch):
    from src.services.generation_provider import GenerationProviderName, GenerationResult
    from src.services.generation_quality_policy import QualityBudget

    _bind_cast(monkeypatch)
    # Run the inner task and provider adapter, replacing only the actual inference.
    monkeypatch.setattr(tasks.generate_video_task, "run", _single_task_run)
    monkeypatch.setattr(tasks.generate_video_task, "update_state", Mock())
    monkeypatch.setattr("src.services.comfyui_service.get_comfyui_service", Mock())
    monkeypatch.setattr(tasks, "_current_scene_story_contract", lambda *_: {})
    monkeypatch.setattr(tasks, "_visible_characters_for_scene", lambda s, *_: [{"name": s.character_name}])
    monkeypatch.setattr(tasks, "_frozen_spatial_contract_for_generation", lambda *_: None)
    monkeypatch.setattr(tasks, "_frozen_continuity_contract_for_generation", lambda *_: None)
    monkeypatch.setattr(tasks.SpatialControlAssetService, "get_project_pack", lambda *_: None)
    monkeypatch.setattr(tasks, "_character_reference_bindings_for_scenes", lambda *_: [])
    monkeypatch.setattr(tasks, "video_quality_budget", lambda *_: QualityBudget(1, 0, 1, "test"))
    monkeypatch.setattr(tasks, "video_technical_score", lambda *a, **kwargs: 5)
    monkeypatch.setattr(tasks, "audit_video_output_contract", lambda *_a, **_kw: {"status": "passed"})
    extra = SimpleNamespace(**{**vars(sequence.scenes[0]), "id": 3, "scene_number": 3, "character_name": "Carol"})
    query = sequence.db.query.return_value.filter.return_value
    query.order_by.return_value.all.side_effect = [sequence.scenes, [*sequence.scenes, extra], [*sequence.scenes, extra]]
    assets = []

    def references(scenes, *_):
        assets.append([s.character_name for s in scenes])
        return {"images": [s.image_path for s in scenes]}

    monkeypatch.setattr(tasks, "_multimodal_references_for_sequence", references)
    requests = []

    def generate(request):
        requests.append(request)
        Path(request.output_path).write_bytes(b"raw")
        return GenerationResult("seedance_api", request.output_path, "video", {})

    provider = SimpleNamespace(name=GenerationProviderName.SEEDANCE_API, generate_video=generate)
    monkeypatch.setattr(tasks, "get_generation_provider", lambda *_: provider)

    def normalize(source, destination, *_args, **kwargs):
        Path(destination).write_bytes(b"normalized")
        return destination

    monkeypatch.setattr(tasks.get_video_director_service(), "normalize_clip", normalize)
    reviews = []

    def review(path, payload, report, reference):
        reviews.append((payload, reference))
        result = {"status": "passed", "average": 5, "video_sha256": tasks.file_hash(Path(path))}
        tasks.write_report(report, result)
        return result

    monkeypatch.setattr(tasks, "GenerationReviewService", lambda: SimpleNamespace(review_video=review))
    face = Mock(return_value={"status": "passed"})
    monkeypatch.setattr(tasks, "audit_video_identity", face)
    original_split = tasks.split_sequence_video

    def split(*args):
        assert sequence.scenes[0].video_path == str(sequence.root / "shot-1.mp4")
        sequence.db.commit.assert_not_called()
        original_split(*args)

    monkeypatch.setattr(tasks, "split_sequence_video", split)
    assert sequence.run(provider="seedance_api")["status"] == "completed"
    assert assets == [["Alice", "Bob"]]
    assert len(requests) == 1
    assert [item["scene_number"] for item in requests[0].shot_plan["shots"]] == [1, 2]
    assert len(reviews) == 2
    for payload, reference in reviews:
        assert reference is None
        assert payload["shot_plan"]["sequence_level"] is True
        assert payload["shot_plan"]["multi_shot"] is True
        assert [item["scene_number"] for item in payload["sequence_shots"]] == [1, 2]
        assert payload.get("visible_characters") == []
        assert not payload.get("dialogue") and not payload.get("story_contract")
    assert [call.args[1] for call in face.call_args_list] == ["Alice.png", "Bob.png"]
    sequence.db.commit.assert_called_once()


@pytest.mark.parametrize("failed_step", ["database", "manifest"])
def test_publication_failure_recovers_both_videos_and_old_reports(sequence, monkeypatch, failed_step):
    paths = [Path(s.video_path) for s in sequence.scenes]
    for path in paths:
        path.with_suffix(".quality.json").write_text('{"status":"old"}')
        path.with_suffix(".last_frame.png").write_bytes(b"old frame")
    if failed_step == "database":
        sequence.db.commit.side_effect = RuntimeError("database refused commit")
    else:
        write_manifest = tasks._write_sequence_manifest

        def fail_completion(path, manifest):
            if manifest["status"] == "completed":
                raise OSError("manifest unavailable")
            return write_manifest(path, manifest)

        monkeypatch.setattr(tasks, "_write_sequence_manifest", fail_completion)
    with pytest.raises((RuntimeError, OSError), match=failed_step):
        sequence.run()
    assert [path.read_bytes() for path in paths] == [b"original-Alice", b"original-Bob"]
    for path in paths:
        assert json.loads(path.with_suffix(".quality.json").read_text()) == {"status": "old"}
        assert path.with_suffix(".last_frame.png").read_bytes() == b"old frame"
        assert not path.with_suffix(".provider.json").exists()
    sequence.db.rollback.assert_called_once()
    if failed_step == "manifest":
        sequence.db.commit.assert_not_called()
    manifest = json.loads((sequence.root / "sequence_42.sequence.json").read_text())
    assert manifest["status"] == "failed"
    assert "published_video_paths" not in manifest
    assert not list(sequence.root.glob("*.bak"))


def test_progress_outage_after_commit_cannot_reclassify_published_sequence(sequence, monkeypatch):
    def report(**kwargs):
        if kwargs["meta"].get("step") == "sequence_completed":
            raise ConnectionError("result backend offline")

    monkeypatch.setattr(tasks.generate_sequence_video_task, "update_state", report)
    assert sequence.run()["status"] == "completed"
    manifest = json.loads((sequence.root / "sequence_42.sequence.json").read_text())
    assert manifest["status"] == "completed"
    assert [Path(p).read_bytes() for p in manifest["published_video_paths"]] == [b"new-1", b"new-2"]
    sequence.db.commit.assert_called_once()
    sequence.db.rollback.assert_not_called()


def test_rollback_and_retake_of_same_shot_are_serialized(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event

    output = tmp_path / "shot.mp4"
    output.write_bytes(b"old")
    shot_a = tmp_path / "first.mp4"
    shot_b = tmp_path / "next.mp4"
    shot_a.write_bytes(b"first")
    shot_b.write_bytes(b"next")
    shot_b.with_suffix(".quality.json").write_text('{"status":"passed"}')
    finalizing = Event()
    waiting = Event()
    lock = tasks.json_update_lock

    @contextmanager
    def watch_attempt(path):
        if finalizing.is_set():
            # This probe must fail while the earlier publisher can still roll back.
            with pytest.raises(BlockingIOError):
                with lock(path, blocking=False):
                    pass
            waiting.set()
        with lock(path):
            yield

    monkeypatch.setattr(tasks, "json_update_lock", watch_attempt)

    def reject_first():
        finalizing.set()
        assert waiting.wait(5)
        assert output.read_bytes() == b"first"
        raise RuntimeError("database rollback")

    publish = tasks._publish_sequence_artifacts_atomically
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(publish, [shot_a], [output], finalize=reject_first)
        assert finalizing.wait(5)
        second = executor.submit(publish, [shot_b], [output])
        with pytest.raises(RuntimeError, match="database rollback"):
            first.result(timeout=10)
        second.result(timeout=10)
    assert output.read_bytes() == b"next"
    assert json.loads(output.with_suffix(".quality.json").read_text())["status"] == "passed"
    assert not list(tmp_path.glob("*.bak"))


def test_publication_rejects_duplicate_or_overlapping_artifacts_before_replacing(tmp_path):
    paths = [tmp_path / name for name in ("first.mp4", "second.mp4", "published.mp4")]
    for path in paths:
        path.write_bytes(path.name.encode())
    for outputs in ([paths[2]] * 2, [paths[2], paths[0]], [paths[2], paths[2].with_suffix(".mov")]):
        with pytest.raises(ValueError, match="distinct"):
            tasks._publish_sequence_artifacts_atomically(paths[:2], outputs)
    assert all(p.read_bytes() == p.name.encode() for p in paths)
