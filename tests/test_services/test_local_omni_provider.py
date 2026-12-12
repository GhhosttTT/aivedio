"""vLLM-Omni HTTP contracts plus actual MP4 validation and handoff to composition."""

import hashlib
import json
import shutil
import subprocess
from dataclasses import replace
from email.parser import BytesParser
from email.policy import default
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from src.services.generation_provider import (
    GenerationCancelledError,
    GenerationProviderError,
    VideoGenerationRequest,
    get_generation_provider,
)
from src.services.local_omni_provider import LocalOmniProvider, LTX_MODEL, ltx_canvas, ltx_frames

BASE = "http://127.0.0.1:8098/v1/videos"
JOB = {"id": "video_gen_1", "status": "completed", "model": LTX_MODEL}


@pytest.fixture
def server(monkeypatch):
    client = httpx.Client
    requests = []
    responses = []

    def respond(request):
        requests.append(request)
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw)
    )
    monkeypatch.setenv("LOCAL_OMNI_ENDPOINT", BASE)
    monkeypatch.setenv("LOCAL_OMNI_POLL_INTERVAL_SECONDS", "0.001")
    monkeypatch.setenv("LOCAL_OMNI_API_KEY", "")
    return requests, responses


@pytest.fixture
def job(tmp_path):
    return VideoGenerationRequest(
        prompt="静水涟漪",
        output_path=str(tmp_path / "clip.mp4"),
        width=160,
        height=96,
        fps=24,
        duration_seconds=2,
        seed=0,
        generate_audio=True,
    )


def form(request):
    raw = b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n"
    data = BytesParser(policy=default).parsebytes(raw + request.content)
    return {
        p.get_param("name", header="content-disposition"): p.get_payload(decode=True)
        for p in data.iter_parts()
    }


def clip(path, audio=True, size="160x96", duration=2.04):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("requires ffmpeg and ffprobe")
    command = [
        "ffmpeg",
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={size}:rate=24:duration={duration}",
    ]
    if audio:
        command += [
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=500:sample_rate=48000:duration=2.04",
            "-ac",
            "2",
            "-c:a",
            "aac",
        ]
    subprocess.run([*command, "-c:v", "libx264", "-preset", "ultrafast", str(path)], check=True)
    return path.read_bytes()


def result(content):
    return httpx.Response(200, content=content, headers={"content-type": "video/mp4"})


def test_real_omni_shot_keeps_first_frame_contract_and_native_sound(
    server, job, tmp_path, monkeypatch
):
    from src.config import settings
    from src.tasks.video_tasks import (
        _ComfyVideoGenerator,
        _multimodal_references_for_scene,
        _write_provider_metadata,
        _preserve_generated_audio,
    )
    from src.tasks.composition_tasks import _native_audio_is_ready_for_video_paths
    from src.services.video_composer import VideoComposer
    from src.services.video_director_service import get_video_director_service

    monkeypatch.setenv("LOCAL_OMNI_API_KEY", "unit-test-only")
    monkeypatch.setenv("HTTP_VIDEO_REQUEST_MODE", "multi_shot")
    monkeypatch.setenv("HTTP_VIDEO_SEQUENCE_LEVEL_MULTI_SHOT", "true")
    monkeypatch.setattr(settings, "GENERATION_WIDTH", 768)
    monkeypatch.setattr(settings, "GENERATION_HEIGHT", 1344)
    requests, responses = server
    first = tmp_path / "scene.png"
    Image.new("RGB", (48, 84)).save(first)
    media = clip(tmp_path / "worker.mp4", size="480x832")
    responses.extend(
        [
            httpx.Response(200, json={**JOB, "status": "queued"}),
            httpx.Response(200, json={**JOB, "status": "in_progress", "progress": 40}),
            httpx.Response(200, json=JOB),
            result(media),
        ]
    )
    scene = SimpleNamespace(
        id=8,
        image_prompt=job.prompt,
        visual_description="water",
        project_id=None,
        image_path=str(first),
        audio_path="tts.wav",
    )
    provider = get_generation_provider("local_omni")
    assert isinstance(provider, LocalOmniProvider)
    generator = _ComfyVideoGenerator(scene, provider)
    refs = _multimodal_references_for_scene(scene, 1, None, "local_omni")
    generator.with_multimodal_references(**refs)
    output = generator.generate_video(str(first), job.output_path, 16, 8, 127, 0.02)
    assert [(r.method, str(r.url)) for r in requests] == [
        ("POST", BASE),
        ("GET", BASE + "/video_gen_1"),
        ("GET", BASE + "/video_gen_1"),
        ("GET", BASE + "/video_gen_1/content"),
    ]
    assert all(r.headers["authorization"] == "Bearer unit-test-only" for r in requests)
    fields = form(requests[0])
    assert fields["input_reference"] == first.read_bytes()
    assert fields["model"].decode() == LTX_MODEL
    assert fields["num_frames"] == b"49"
    assert fields["fps"] == b"24" and fields["num_inference_steps"] == b"8"
    assert fields["height"] == b"832" and fields["width"] == b"480"
    assert "negative_prompt" not in fields and "audio_reference" not in fields
    meta = generator.last_result_metadata
    assert meta["video_sha256"] == hashlib.sha256(media).hexdigest()
    assert "unit-test-only" not in json.dumps(meta)
    contract = meta["request_contract"]
    assert contract["request_mode"] == "first_frame" and contract["model"] == LTX_MODEL
    assert contract["fps"] == 24 and contract["height"] == 832
    assert contract["generate_audio"] and not contract["return_last_frame"]
    assert contract["negative_prompt_fingerprint"] is None
    assert (
        contract["reference_assets"][0]["sha256"] == hashlib.sha256(first.read_bytes()).hexdigest()
    )
    assert not provider._pending_task_path(output).exists()
    assert _preserve_generated_audio("local_omni", None, refs)
    assert not _preserve_generated_audio("local_omni", False, refs)
    normalized = get_video_director_service().normalize_clip(
        output,
        str(tmp_path / "normalized.mp4"),
        target_duration=2,
        preserve_audio=True,
        preserve_provider_quality=True,
    )
    _write_provider_metadata(normalized, {**meta, "native_audio_requested": True})
    assert _native_audio_is_ready_for_video_paths([normalized], VideoComposer())


def test_text_video_resumes_after_timeout_without_duplicate_submit(server, job, tmp_path):
    requests, responses = server
    media = clip(tmp_path / "worker.mp4")
    responses.extend(
        [
            httpx.Response(200, json=JOB),
            httpx.Response(200, json={**JOB, "status": "queued"}),
            httpx.Response(200, json=JOB),
            result(media),
        ]
    )
    provider = LocalOmniProvider()
    provider.max_polls = 1
    with pytest.raises(GenerationProviderError, match="timed out"):
        provider.generate_video(job)
    assert "authorization" not in requests[0].headers
    fields = form(requests[0])
    assert fields["seed"] == b"0" and fields["prompt"].decode() == job.prompt
    assert "input_reference" not in fields
    with pytest.raises(GenerationProviderError, match="different video request"):
        provider.generate_video(replace(job, prompt="different"))
    output = provider.generate_video(job)
    assert output.metadata["resumed_pending_task"]
    assert sum(r.method == "POST" for r in requests) == 1
    assert Path(output.output_path).read_bytes() == media


@pytest.mark.parametrize(
    "change",
    [
        {"multi_shot": True},
        {"negative_prompt": "blur"},
        {"model": "other"},
        {"end_image": "a.png"},
        {"reference_videos": ["v.mp4"]},
        {"request_mode": "first_frame"},
        {"reference_audios": ["tts.wav"]},
        {"width": 161},
        {"duration_seconds": float("nan")},
        {"reference_image": "https://example.org/a.png"},
        {"draft": True},
        {"resolution": "4k"},
    ],
)
def test_rejects_unsupported_controls_before_post(server, job, change):
    with pytest.raises(GenerationProviderError):
        LocalOmniProvider().generate_video(replace(job, **change))
    assert not server[0]


def test_cancel_aborts_only_accepted_job(server, job):
    requests, responses = server
    responses.extend([httpx.Response(200, json=JOB), httpx.Response(200, json={"deleted": True})])
    provider = LocalOmniProvider()
    with pytest.raises(GenerationCancelledError):
        provider.generate_video(replace(job, cancellation_check=lambda: bool(requests)))
    assert [(r.method, str(r.url)) for r in requests] == [
        ("POST", BASE),
        ("DELETE", BASE + "/video_gen_1"),
    ]
    assert not provider._pending_task_path(job.output_path).exists()


@pytest.mark.parametrize(
    "problem", ["no_audio", "wrong_size", "invalid", "id", "mismatch", "failed", "transport"]
)
def test_bad_result_keeps_previous_video(server, job, tmp_path, problem):
    requests, responses = server
    target = Path(job.output_path)
    target.write_bytes(b"previous")
    responses.append(httpx.Response(200, json={"id": "../other"} if problem == "id" else JOB))
    if problem == "failed":
        responses.append(
            httpx.Response(500, json={**JOB, "status": "failed", "error": {"message": "OOM"}})
        )
    elif problem == "transport":
        responses.append(httpx.ReadTimeout("offline"))
    else:
        responses.append(
            httpx.Response(200, json={**JOB, "id": "different"} if problem == "mismatch" else JOB)
        )
        content = b"invalid"
        if problem in ("no_audio", "wrong_size"):
            content = clip(
                tmp_path / "worker.mp4",
                audio=problem != "no_audio",
                size="192x96" if problem == "wrong_size" else "160x96",
            )
        responses.append(result(content))
    provider = LocalOmniProvider()
    with pytest.raises(GenerationProviderError):
        provider.generate_video(job)
    assert target.read_bytes() == b"previous"
    assert not list(tmp_path.glob("*.part.mp4"))
    assert sum(r.method == "POST" for r in requests) == 1
    if problem in ("failed", "no_audio", "wrong_size", "invalid"):
        assert not provider._pending_task_path(job.output_path).exists()
    if problem in ("transport", "id", "mismatch"):
        assert provider._pending_task_path(job.output_path).exists()


def test_ambiguous_submission_requires_check_before_new_job(server, job):
    requests, responses = server
    responses.append(httpx.ReadTimeout("lost response"))
    provider = LocalOmniProvider()
    with pytest.raises(GenerationProviderError, match="lost response"):
        provider.generate_video(job)
    with pytest.raises(GenerationProviderError, match="Unconfirmed"):
        provider.generate_video(job)
    path = provider._pending_task_path(job.output_path)
    assert job.prompt not in path.read_text()
    assert [r.method for r in requests] == ["POST"]


@pytest.mark.parametrize("invalid", ["{", "[]", '{"provider_task_id":"video_gen_1"}'])
def test_broken_pending_record_cannot_submit_or_cancel(server, job, invalid):
    provider = LocalOmniProvider()
    path = provider._pending_task_path(job.output_path)
    path.write_text(invalid)
    with pytest.raises(GenerationProviderError):
        provider.generate_video(replace(job, cancellation_check=lambda: True))
    assert path.read_text() == invalid
    assert not server[0]


def test_definitive_rejection_releases_submission_marker(server, job):
    _, responses = server
    responses.extend([httpx.ConnectError("refused"), httpx.Response(422)])
    provider = LocalOmniProvider()
    for _ in range(2):
        with pytest.raises(GenerationProviderError):
            provider.generate_video(job)
        assert not provider._pending_task_path(job.output_path).exists()


def test_omni_opt_out_removes_real_audio_and_respects_duration(server, job, tmp_path):
    from src.services.video_quality_metrics import video_candidate_metrics
    from src.tasks.video_tasks import _normalization_duration_for_provider

    _, responses = server
    media = clip(tmp_path / "worker.mp4")
    responses.extend([httpx.Response(200, json=JOB), httpx.Response(200, json=JOB), result(media)])
    output = LocalOmniProvider().generate_video(replace(job, generate_audio=False))
    metrics = video_candidate_metrics(output.output_path)
    assert metrics["audio_present"] is False
    assert metrics["fps"] == 24
    assert (
        output.metadata["video_sha256"]
        == hashlib.sha256(Path(output.output_path).read_bytes()).hexdigest()
    )
    assert (
        _normalization_duration_for_provider(
            "local_omni",
            "first_frame",
            False,
            SimpleNamespace(target_duration_seconds=3.6),
            {"selected_provider_metadata": output.metadata},
        )
        == 2
    )


def test_audio_cannot_mask_short_video_stream(server, job, tmp_path):
    from src.services.local_omni_provider import OmniArtifactError
    from src.services.video_quality_metrics import video_candidate_metrics

    media = tmp_path / "truncated.mp4"
    content = clip(media, duration=1)
    metrics = video_candidate_metrics(str(media))
    assert metrics["duration_seconds"] > 2
    assert metrics["video_frame_count"] == 24
    assert metrics["audio_duration_delta_seconds"] > 0.9
    server[1].extend(
        [httpx.Response(200, json=JOB), httpx.Response(200, json=JOB), result(content)]
    )
    provider = LocalOmniProvider()
    with pytest.raises(OmniArtifactError, match="frame rate or duration"):
        provider.generate_video(job)
    assert not provider._pending_task_path(job.output_path).exists()


@pytest.mark.parametrize("timeout", [True, False])
def test_cancel_during_poll_only_deletes_original_job(server, job, timeout):
    requests, responses = server
    status = (
        httpx.ReadTimeout("late")
        if timeout
        else httpx.Response(
            200,
            json={
                **JOB,
                "status": "in_progress",
                "request_id": "trace2",
                "task_id": "task3",
            },
        )
    )
    responses.extend(
        [httpx.Response(200, json=JOB), status, httpx.Response(200, json={"deleted": True})]
    )
    provider = LocalOmniProvider()
    with pytest.raises(GenerationCancelledError):
        provider.generate_video(replace(job, cancellation_check=lambda: len(requests) >= 2))
    assert [(r.method, str(r.url)) for r in requests][-1] == ("DELETE", BASE + "/video_gen_1")
    assert not provider._pending_task_path(job.output_path).exists()


def test_second_candidate_timeout_restores_only_matching_task(server, job, monkeypatch, tmp_path):
    from src.services import task_recovery
    from src.tasks.video_tasks import _candidate_video_path

    monkeypatch.setattr(task_recovery, "get_scene_video_path", lambda *_: job.output_path)
    requests, responses = server
    media = clip(tmp_path / "worker.mp4")
    first = replace(
        job, seed=101, local_task_id=4, output_path=_candidate_video_path(job.output_path, 1)
    )
    second = replace(
        job, seed=102, local_task_id=4, output_path=_candidate_video_path(job.output_path, 2)
    )
    second_job = {**JOB, "id": "video_gen_2"}
    responses.extend(
        [
            httpx.Response(200, json=JOB),
            httpx.Response(200, json=JOB),
            result(media),
            httpx.Response(200, json=second_job),
            httpx.ReadTimeout("poll failed"),
            httpx.Response(200, json=second_job),
            result(media),
        ]
    )
    provider = LocalOmniProvider()
    provider.generate_video(first)
    with pytest.raises(GenerationProviderError, match="poll failed"):
        provider.generate_video(second)
    assert task_recovery.load_pending_video_options(1, [8], 5) is None
    options = task_recovery.load_pending_video_options(1, [8], 4)
    assert options["provider"] == "local_omni"
    assert "duration_seconds" not in options
    retry = {"local_task_id": 5, "resume_from_task_id": 4}
    with pytest.raises(GenerationProviderError, match="different"):
        provider.generate_video(replace(first, prompt="changed", **retry))
    reused = provider.generate_video(replace(first, **retry))
    assert reused.metadata["reused_candidate"]
    assert reused.metadata["provider_task_id"] == JOB["id"]
    resumed = provider.generate_video(replace(second, **retry))
    assert resumed.metadata["resumed_pending_task"]
    assert resumed.metadata["provider_task_id"] == second_job["id"]
    assert sum(r.method == "POST" for r in requests) == 2
    assert task_recovery.load_pending_video_options(1, [8], 5) is None


def test_concurrent_submit_checks_reservation_before_post(server, job, monkeypatch):
    posts = []
    competing = LocalOmniProvider()

    def post(client, *args, **kwargs):
        posts.append(args[0])
        assert len(posts) == 1
        with pytest.raises(GenerationProviderError, match="Unconfirmed"):
            competing.generate_video(job)
        raise httpx.ReadTimeout("accepted but no id")

    with httpx.Client() as client:
        monkeypatch.setattr(type(client), "post", post)
    with pytest.raises(GenerationProviderError, match="accepted but no id"):
        LocalOmniProvider().generate_video(job)
    assert posts == [BASE]


def test_hybrid_cannot_silently_route_omni_to_comfy(server, monkeypatch):
    from src.services import video_engine_preflight as engines

    monkeypatch.setenv("GENERATION_PRIMARY_PROVIDER", "local_omni")
    monkeypatch.setattr(
        engines, "preflight_video_workflow", lambda *_: pytest.fail("unexpected graph")
    )
    assert (
        engines.preflight_production_video_engine(provider_override="hybrid")["status"]
        == "production_not_ready"
    )
    with pytest.raises(GenerationProviderError, match="hybrid"):
        get_generation_provider("hybrid")
    assert not server[0]


def test_preflight_checks_actual_model_and_skips_comfy_video(server, monkeypatch):
    from src.services import video_engine_preflight as engines

    monkeypatch.setattr(
        engines, "preflight_video_workflow", lambda *_: pytest.fail("unrelated graph")
    )
    requests, responses = server
    responses.extend(
        [
            httpx.Response(200, json={"data": [{"id": "wrong"}]}),
            httpx.Response(200, json={"data": [{"id": LTX_MODEL}]}),
        ]
    )
    preflight = engines.preflight_production_video_engine
    assert (
        preflight(provider_override="local_omni", request_mode_override="extend")["status"]
        == "production_not_ready"
    )
    assert preflight(provider_override="local_omni")["status"] == "production_not_ready"
    ready = preflight(provider_override="local_omni")
    assert ready["status"] == "ready_for_production_video_test"
    assert ready["end_frame"]["status"] == "skipped"
    assert ready["provider"]["capabilities"]["native_audio"]
    assert [str(r.url) for r in requests] == [BASE.replace("/videos", "/models")] * 2


def test_production_api_rejects_incompatible_options_before_queueing():
    from fastapi import HTTPException
    from src.api.routes.projects import ProductionOptions, _normalized_production_options

    for params in [
        {"multi_shot": True},
        {"request_mode": "first_last_frame"},
        {"return_last_frame": True},
        {"output_format": "mov"},
        {"model": "wrong"},
    ]:
        with pytest.raises(HTTPException) as error:
            _normalized_production_options(ProductionOptions(provider="local_omni", **params))
        assert error.value.status_code == 422
    _normalized_production_options(
        ProductionOptions(provider="local_omni", request_mode="first_frame")
    )


def test_ltx_grid_rounds_up_temporal_coverage_and_preserves_orientation():
    assert ltx_frames(5.0, 24) == 121
    assert ltx_frames(3.6, 24) == 89
    assert ltx_canvas(1920, 1080, "1080p") == (1920, 1088)
    assert ltx_canvas(768, 1344, "720p") == (736, 1280)


def test_standalone_omni_validation_uses_production_pipeline_and_same_clip(
    server, tmp_path, monkeypatch,
):
    from scripts import validate_local_generation as validator
    from src.config import settings
    from src.services import generation_review as review
    from src.services.production_readiness import ProductionReadinessService, storage_manager

    requests, responses = server
    monkeypatch.setattr(settings, "GENERATION_WIDTH", 768)
    monkeypatch.setattr(settings, "GENERATION_HEIGHT", 1344)
    monkeypatch.setattr(settings, "GENERATION_MIN_QUALITY_PASSES", 1)
    monkeypatch.setattr(settings, "GENERATION_VIDEO_CANDIDATES", 1)
    monkeypatch.setattr(settings, "GENERATION_MAX_VIDEO_CANDIDATES", 1)
    monkeypatch.setattr(settings, "GENERATION_VIDEO_REFINEMENT_PASSES", 0)
    monkeypatch.setattr(settings, "GENERATION_REQUIRE_VIDEO_REVIEW", True)
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    output = tmp_path / "validation-omni" / "480p"
    video = tmp_path / "worker.mp4"
    media = clip(video, size="480x832")
    first = tmp_path / "first.png"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(video), "-frames:v", "1", str(first)], check=True)
    responses.extend([
        httpx.Response(200, json={"data": [{"id": LTX_MODEL}]}),
        httpx.Response(200, json=JOB), httpx.Response(200, json=JOB), result(media),
    ])

    def mock_review(self, path, scene, report_path, reference):
        assert reference == str(first.resolve())
        def scores(features):
            return {name: {"score": 5, "evidence": "visible throughout the sample"} for name in features}
        scores_by_gate = scores(["facial_identity", "identity_consistency", "temporal_consistency",
                                 "story_match", "composition", "aesthetic_quality", "visual_integrity"])
        scores_by_gate.update(
            video_aesthetic_scores=scores(review.VIDEO_AESTHETIC_FEATURES),
            platform_reference_scores=scores(review.PLATFORM_REFERENCE_FEATURES),
            video_performance_scores=scores(review.VIDEO_PERFORMANCE_FEATURES),
        )
        report = {
            "status": "passed", "average": 5, "video_sha256": review.file_hash(Path(path)),
            "batches": [{"platform_score": 5, "review": scores_by_gate}],
        }
        review.write_report(report_path, report)
        return report

    monkeypatch.setattr(review.GenerationReviewService, "review_video", mock_review)
    result_report = validator.render_omni_sample(output, first, "她转身看向窗外。", "480p", 2)
    assert len(requests) == 4
    assert result_report["status"] == "passed"
    clip_path = Path(result_report["video"])
    metadata = json.loads(clip_path.with_suffix(".quality.json").read_text())["selected_provider_metadata"]
    assert metadata["first_frame_review_requirements"] == ["identity_reference", "motion_control"]
    digest = validator._sha256(clip_path)
    assert digest == result_report["video_sha256"]
    summary = validator.summarize_validation(output)
    assert summary["checks"]["video_workflow_ready"]
    assert not summary["checks"]["temporal_keyframes_required"]
    assert not summary["checks"]["local_engine_sample_coverage_passed"]
    review.write_report(output / "manual_review.json", {"clip": {"candidate_video": "omni-shot/clip.mp4"}})
    review.write_report(output / "seed_dance_baseline_comparison.json", {"candidate_sha256": digest})
    summary = validator.summarize_validation(output)
    assert summary["checks"]["local_engine_sample_coverage_passed"]
    assert summary["status"] != "ready_for_seed_dance_candidate"
    review.write_report(output / "validation_summary.json", summary)
    check = ProductionReadinessService(None)._sample_validation_check
    warnings = []
    assert check(warnings, "local_omni")["local_video_model"]["binding_matches"]
    assert not any(w.code == "sample_validation_omni_clip_missing" for w in warnings)
    clip_path.write_bytes(b"replacement")
    assert not validator.summarize_validation(output)["checks"]["local_engine_sample_coverage_passed"]
    check(warnings, "local_omni")
    assert any(w.code == "sample_validation_omni_clip_missing" for w in warnings)
    monkeypatch.setenv("LOCAL_OMNI_ENDPOINT", "https://changed.invalid/v1/videos")
    assert not check([], "local_omni")["local_video_model"]["binding_matches"]


def test_first_frame_review_requires_motion_identity_and_separate_faces():
    from src.tasks.video_tasks import _first_frame_review_error

    metadata = {"first_frame_review_requirements": [
        "identity_reference", "performance_control", "motion_control", "multi_character",
    ]}
    gate = {"status": "passed", "average": 4.8, "min_score": 4.0}
    review = {"gate_evidence_complete": True, "character_distinctiveness_gate": gate, "video_performance_gate": gate}
    metrics = {"motion_energy": 4, "start_frame_reference": {"status": "available", "score": 5}}
    assert _first_frame_review_error(review, metadata, metrics) is None
    for key in review:
        assert _first_frame_review_error({**review, key: None}, metadata, metrics)
    assert _first_frame_review_error(review, metadata, {**metrics, "motion_energy": 0})
    assert _first_frame_review_error(review, metadata, {**metrics, "start_frame_reference": None})


def test_directed_omni_dialogue_keeps_exact_line_and_requires_cast_evidence(job):
    from src.services.local_omni_provider import prepare_omni_shot
    from src.services.shot_complexity_service import infer_shot_execution_contract
    from src.services.video_director_service import VideoDirectorService

    line = "现在还有时间。"
    scene = SimpleNamespace(visual_description="她沉默片刻", image_prompt="", dialogue=line,
                            shot_spec=infer_shot_execution_contract("她沉默片刻", line, ["Alice", "Bob"]))
    director = VideoDirectorService(provider="local_omni")
    plan = director.plan_scene(scene)
    assert line in plan.director_prompt
    request = replace(job, request_mode="first_frame", reference_image="opening.png", shot_plan=plan.as_dict())
    with pytest.raises(GenerationProviderError, match="multi-character"):
        prepare_omni_shot(request)
    plan = director.plan_scene(scene, visible_characters=[{"name": "Alice"}, {"name": "Bob"}])
    assert prepare_omni_shot(replace(request, shot_plan=plan.as_dict())).fps == 24
