import copy
import hashlib

import pytest

from scripts import validate_local_generation as validator
from src.config import settings
from src.services import motion_track_review as review, motion_tracks
from src.tasks import video_tasks

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")


def paths(hold=False):
    start = {"t": 0, "x": 0.5, "y": 0.5}
    points = [start]
    if hold:
        points.append({**start, "t": 0.5})
    points.append({"t": 1, "x": 0.75, "y": 0.5})
    return [{"points": points}]


def video(tmp_path, direction=1, hold=False, textured=True, frames=25, name="sample.mp4"):
    path = tmp_path / name
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), frames * 24 / 25, (320, 192))
    assert writer.isOpened()
    tile = np.random.default_rng(50).integers(15, 245, (26, 26, 3), dtype=np.uint8)
    for i in range(frames):
        frame = np.full((192, 320, 3), 25, dtype=np.uint8)
        t = i / (frames - 1)
        x = 160 + round(80 * direction * (max(0, 2 * t - 1) if hold else t))
        if textured:
            frame[83:109, x - 13:x + 13] = tile
        writer.write(frame)
    writer.release()
    return path


def contract(tracks):
    return {"duration_seconds": 1, "fps": 24, "width": 320, "height": 192,
            "motion_tracks": motion_tracks.track_signature(tracks, 25, 320, 192)}


@pytest.mark.parametrize("frames,hold", [(25, False), (25, True), (50, True)])
def test_tracks_motion_and_holds_after_frame_rate_conversion(tmp_path, frames, hold):
    requested = paths(hold)
    path = video(tmp_path, hold=hold, frames=frames)
    result = review.review_video(path, requested, contract(requested))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert review.matches(result, contract(requested)["motion_tracks"], digest), result
    assert result["measured_frames"] == frames
    assert result["tracks"][0]["mean_error_px"] < 2


@pytest.mark.parametrize("direction,hold,textured", [(-1, False, True), (0, False, True),
                                                    (1, True, True), (1, False, False)])
def test_wrong_direction_static_wrong_timing_and_missing_evidence_fail(tmp_path, direction, hold, textured):
    path = video(tmp_path, direction=direction, hold=hold, textured=textured)
    result = review.review_video(path, paths(), contract(paths()))
    assert result["status"] in {"failed", "unavailable"}, result
    assert not review.matches(result, contract(paths())["motion_tracks"], hashlib.sha256(path.read_bytes()).hexdigest())


def test_scoring_uses_all_tracks_and_rejects_changed_signatures(tmp_path):
    path = video(tmp_path)
    requested = paths()
    other = paths()
    other[0]["points"][-1]["x"] = 0.25
    result = review.review_video(path, requested + other, contract(requested + other))
    assert result["status"] == "failed"
    assert review.review_video(path, other, contract(requested))["status"] == "unavailable"
    assert review.review_video(path, paths(True), contract(paths(True)))["status"] == "failed"


def test_reject_failed_candidate_even_with_optional_editorial_review(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "GENERATION_REQUIRE_VIDEO_REVIEW", False)
    path = video(tmp_path, direction=-1)
    candidate = {"path": str(path), "status": "passed", "average": 5, "technical_metrics": {},
                 "shot_plan": {"shot_spec": {"motion_tracks": paths()}},
                 "provider_metadata": {"request_contract": contract(paths())}}
    video_tasks._attach_video_technical_metrics(candidate)
    assert not video_tasks._video_candidate_passes(candidate)
    assert video_tasks._final_video_acceptance_error(candidate, True, True, True, True, True, 5)
    with pytest.raises(video_tasks.ReviewError):
        video_tasks._select_best_video_candidate([candidate], str(tmp_path / "final.mp4"), tmp_path / "quality.json")
    assert not (tmp_path / "final.mp4").exists()
    del candidate["technical_metrics"]["motion_track_adherence"]
    assert video_tasks._motion_track_error(candidate)


def _track_sample(tmp_path):
    path = video(tmp_path)
    requested = paths()
    params = contract(requested)
    evidence = review.review_video(path, requested, params)
    route = {"engine_id": "track", "model_profile": motion_tracks.PROFILE,
             "requested_capabilities": ["motion_tracks", "motion_control"],
             "selection_reasons": ["required:motion_tracks", "required:motion_control"]}
    params.update(local_engine_route=route, engine_assets=[
        {"role": "workflow", "sha256": "a" * 64}, {"role": "workflow_bindings", "sha256": "b" * 64},
    ])
    metadata = {"provider_name": "local_comfyui", "request_contract": params}
    model = {"profile": "engine_registry", "engines": [
        {"engine_id": "track", "model_profile": motion_tracks.PROFILE,
         "workflow_sha256": "a" * 64, "binding_sha256": "b" * 64,
         "capabilities": {"motion_tracks": True, "motion_control": True}},
    ]}
    final = {"path": str(path), "video_sha256": evidence["video_sha256"], "provider_metadata": metadata,
             "status": "passed", "average": 5, "video_aesthetic_gate": {"status": "passed"},
             "video_performance_gate": {"status": "passed"}, "technical_metrics": {"motion_track_adherence": evidence}}
    report = {"status": "passed", "selected_provider_metadata": metadata, "video_sha256": evidence["video_sha256"],
              "final_video_review": final}
    return path, model, report, final, evidence


def test_sample_coverage_checks_workflow_signature_and_current_video(tmp_path):
    path, model, report, final, evidence = _track_sample(tmp_path)

    def passed():
        return validator._local_engine_sample_coverage(model, {"review": report})["passed"]

    assert passed()
    coverage = validator._local_engine_sample_coverage(model, {"review": report})
    assert coverage["motion_track_samples"]["track"]["sha256"] == evidence["video_sha256"]
    assert not video_tasks._motion_track_error(final)
    saved = copy.deepcopy(evidence)
    evidence["tracks"][0]["mean_error_px"] = float("nan")
    assert not passed()
    evidence.clear()
    assert not passed()
    evidence.update(saved)
    model["engines"][0]["binding_sha256"] = "c" * 64
    assert not passed()
    model["engines"][0]["binding_sha256"] = "b" * 64
    path.write_bytes(b"replaced")
    assert not passed()
    assert video_tasks._motion_track_error(final)


def test_readiness_rechecks_sample_bytes(tmp_path, monkeypatch):
    import json
    from src.services import production_readiness as readiness

    validation = tmp_path / "validation"
    validation.mkdir()
    clip, model, report, _, _ = _track_sample(validation)
    model["fingerprint"] = "abc"
    quality = clip.with_suffix(".quality.json")
    quality.write_text(json.dumps(report))
    checks = {"local_engine_sample_coverage": validator._local_engine_sample_coverage(model, {"review": report})}
    (validation / "validation_summary.json").write_text(json.dumps({"local_video_model": model, "checks": checks}))
    monkeypatch.setattr(readiness.storage_manager, "base_path", tmp_path)
    monkeypatch.setattr(settings, "COMFYUI_VIDEO_ENGINE_REGISTRY_PATH", "engines.json")
    monkeypatch.setattr(readiness, "local_video_configuration_fingerprint", lambda: model)
    service = readiness.ProductionReadinessService(None)

    def invalid():
        issues = []
        service._sample_validation_check(issues, "local_comfyui")
        return any(i.code == "sample_validation_motion_track_missing" for i in issues)

    assert not invalid()
    quality.unlink()
    assert invalid()
    quality.write_text(json.dumps(report))
    assert not invalid()
    clip.write_bytes(b"other")
    assert invalid()
