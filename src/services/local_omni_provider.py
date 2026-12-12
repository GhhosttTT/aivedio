"""Asynchronous vLLM-Omni video jobs for a separately hosted LTX-2.5 worker."""

from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import subprocess
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from src.services.generation_provider import (
    ApiVideoProvider,
    GenerationCancelledError,
    GenerationProviderError,
    GenerationProviderName,
    GenerationResult,
    LocalComfyUIProvider,
    VideoGenerationRequest,
    _provider_setting,
)
from src.services.video_quality_metrics import video_candidate_metrics
from src.utils.atomic_json import json_update_lock, write_json_atomic

LTX_MODEL = "Lightricks/LTX-2.5-Diffusers"
LTX_FPS = 24
LTX_MAX_SECONDS = 30
LTX_STEPS = 8
SHORT_EDGES = {"480p": 480, "720p": 736, "1080p": 1088}


def omni_configuration_fingerprint(resolution=None, *, endpoint=None, request_mode="first_frame"):
    """Bind reviews to the actual worker without publishing connection details."""
    if endpoint is None:
        endpoint = _provider_setting("LOCAL_OMNI_ENDPOINT")
    worker = endpoint.strip().rstrip("/")
    contract = {
        "provider": "local_omni", "model": LTX_MODEL,
        "pipeline": "LTX2DistilledOneStagePipeline", "fps": LTX_FPS, "steps": LTX_STEPS,
        "request_mode": request_mode, "output_format": "mp4", "frame_grid": "8k+1",
        "endpoint_sha256": hashlib.sha256(worker.encode()).hexdigest() if worker else "",
    }
    if resolution:
        contract.update(resolution=resolution, short_edge=SHORT_EDGES.get(resolution))
    encoded = json.dumps(contract, sort_keys=True, separators=(",", ":")).encode()
    return {**contract, "fingerprint": hashlib.sha256(encoded).hexdigest()}


class OmniArtifactError(GenerationProviderError):
    """An accepted job finished, but its output cannot be used as a candidate."""


def check_omni_options(
    *, model=None, mode=None, resolution=None, output_format=None, duration=None
):
    if model and model != LTX_MODEL:
        raise GenerationProviderError(f"local_omni requires {LTX_MODEL}")
    if mode and mode not in {"first_frame", "text_to_video"}:
        raise GenerationProviderError("local_omni supports first_frame and text_to_video only")
    if resolution and resolution not in SHORT_EDGES:
        raise GenerationProviderError("local_omni supports 480p, 720p or 1080p")
    if output_format and output_format != "mp4":
        raise GenerationProviderError("local_omni requires MP4 output")
    if duration is not None and not 1 <= float(duration) <= LTX_MAX_SECONDS:
        raise GenerationProviderError("local_omni duration must be between 1 and 30 seconds")


def ltx_canvas(width: int, height: int, resolution: str) -> tuple[int, int]:
    """Respect the project's orientation and the one-stage 32-pixel grid."""
    check_omni_options(resolution=resolution)
    if width <= 0 or height <= 0:
        raise GenerationProviderError("LTX-2.5 requires a positive project canvas")
    short = SHORT_EDGES[resolution]
    long = 32 * round(short * max(width, height) / min(width, height) / 32)
    return (short, long) if width <= height else (long, short)


def ltx_frames(duration: float, fps: int) -> int:
    # Smallest 8k+1 frame count covering the requested runtime at this fps.
    return 8 * math.ceil((duration * fps - 1) / 8) + 1


def prepare_omni_shot(request: VideoGenerationRequest) -> VideoGenerationRequest:
    """Bind the production request and review evidence to actual LTX controls."""
    resolution = request.resolution or "480p"
    width, height = ltx_canvas(request.width, request.height, resolution)
    plan = request.shot_plan or {}
    required = set(plan.get("required_engine_capabilities") or [])
    if required and (not request.reference_image or request.request_mode != "first_frame"):
        raise GenerationProviderError("Directed LTX shots require the approved first frame")
    if "multi_character" in required and (plan.get("visible_character_count") or 0) < 2:
        raise GenerationProviderError("A multi-character LTX shot needs at least two visible character references")
    if required - {"identity_reference", "motion_control", "performance_control", "multi_character"}:
        raise GenerationProviderError("Unsupported first-frame LTX shot requirement")
    divisor = math.gcd(width, height)
    return replace(
        request,
        model=request.model or LTX_MODEL,
        width=width,
        height=height,
        aspect_ratio=f"{width // divisor}:{height // divisor}",
        fps=LTX_FPS,
        negative_prompt=None,
        resolution=resolution,
        output_format=request.output_format or "mp4",
    )


class LocalOmniProvider(ApiVideoProvider):
    name = GenerationProviderName.LOCAL_OMNI
    env_prefix = "LOCAL_OMNI"

    def __init__(self, endpoint=None, api_key=None):
        super().__init__(endpoint, api_key)
        self.endpoint = self.endpoint.strip().rstrip("/")
        self.status_endpoint = self.endpoint + "/{job_id}"
        self.result_endpoint = self.status_endpoint + "/content"
        self.cancel_endpoint = self.status_endpoint
        self._images = LocalComfyUIProvider()

    def generate_image(self, request):
        return self._images.generate_image(request)

    def release_generation_resources(self):
        if self._images._comfyui_service is not None:
            self._images.release_generation_resources()

    def _headers(self):
        return super()._headers() if self.api_key else {"Accept": "application/json"}

    def _ensure_configured(self):
        url = urlsplit(self.endpoint)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
            or not url.path.endswith("/v1/videos")
        ):
            raise GenerationProviderError("Set LOCAL_OMNI_ENDPOINT to a vLLM-Omni /v1/videos URL")
        if (
            self.timeout <= 0
            or self.max_polls < 1
            or not math.isfinite(self.poll_interval)
            or self.poll_interval <= 0
        ):
            raise GenerationProviderError("Invalid local_omni timeout or polling configuration")
        if not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")):
            raise GenerationProviderError("local_omni requires ffmpeg and ffprobe")

    def check_model(self):
        self._ensure_configured()
        with httpx.Client(timeout=3, trust_env=False) as client:
            response = client.get(
                self.endpoint.removesuffix("/videos") + "/models", headers=self._headers()
            )
            response.raise_for_status()
            data = response.json()
        models = data.get("data") if isinstance(data, dict) else None
        if not isinstance(models, list) or not any(
            isinstance(m, dict) and m.get("id") == LTX_MODEL for m in models
        ):
            raise GenerationProviderError(f"vLLM-Omni is not serving {LTX_MODEL}")

    @staticmethod
    def _form(request):
        check_omni_options(
            model=request.model,
            mode=request.request_mode,
            resolution=request.resolution,
            output_format=request.output_format,
            duration=request.duration_seconds,
        )
        if not request.prompt.strip():
            raise GenerationProviderError("local_omni needs a prompt")
        if request.request_mode == "first_frame" and not request.reference_image:
            raise GenerationProviderError("first_frame needs a local image")
        if request.request_mode == "text_to_video" and request.reference_image:
            raise GenerationProviderError("text_to_video cannot accept an image")
        if (
            request.end_image
            or request.keyframe_images
            or request.reference_images
            or request.reference_videos
            or request.reference_audios
            or request.audio_path
            or request.continuity_reference_image
            or request.extend_video
            or request.multi_shot
            or request.draft
            or request.draft_task_id
            or request.camera_fixed
            or request.watermark
            or request.return_last_frame
            or request.negative_prompt
        ):
            raise GenerationProviderError(
                "LTX-2.5 distilled accepts a positive prompt and at most one first frame"
            )
        if (
            request.width <= 0
            or request.height <= 0
            or request.width % 32
            or request.height % 32
            or request.fps <= 0
        ):
            raise GenerationProviderError(
                "LTX-2.5 requires positive fps and dimensions divisible by 32"
            )
        if request.resolution and min(request.width, request.height) < int(request.resolution[:-1]):
            raise GenerationProviderError("LTX-2.5 dimensions are below the requested resolution")
        form = {
            "model": LTX_MODEL,
            "prompt": request.prompt,
            "width": request.width,
            "height": request.height,
            "fps": request.fps,
            "num_frames": ltx_frames(request.duration_seconds, request.fps),
            "num_inference_steps": LTX_STEPS,
        }
        if request.seed >= 0:
            form["seed"] = request.seed
        # Use multipart even for T2V. httpx encodes (None, value) as a form field.
        files = {key: (None, str(value)) for key, value in form.items()}
        if request.reference_image:
            image = Path(request.reference_image)
            mime = {
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
            }.get(image.suffix.lower())
            if not mime or not image.is_file() or not 0 < image.stat().st_size <= 32 * 1024**2:
                raise GenerationProviderError(
                    "Provide a local PNG, JPEG or WebP first frame up to 32 MiB"
                )
            with image.open("rb") as handle:
                content = handle.read(32 * 1024**2 + 1)
            if not 0 < len(content) <= 32 * 1024**2:
                raise GenerationProviderError("Invalid local_omni first frame size")
            files["input_reference"] = (image.name, content, mime)
        return files

    @staticmethod
    def _job_id(value):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", value):
            raise GenerationProviderError("Invalid local_omni video id")
        return value

    @staticmethod
    def _receipt_path(request):
        return Path(request.output_path).with_suffix(".omni.result.json")

    def _reuse_candidate(self, request, fingerprint):
        path = self._receipt_path(request)
        if request.local_task_id is None or not path.is_file():
            return False
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise GenerationProviderError(f"Cannot read local_omni result at {path}") from exc
        if not isinstance(saved, dict) or saved.get("local_task_id") is None:
            raise GenerationProviderError(f"Invalid local_omni result at {path}")
        if saved.get("local_task_id") not in (request.local_task_id, request.resume_from_task_id):
            return False
        if (
            saved.get("request_fingerprint") != fingerprint
            or saved.get("endpoint") != self.endpoint
        ):
            raise GenerationProviderError("Cannot reuse a different local_omni request on retry")
        self._check_cancelled(request.cancellation_check)
        if saved.get("rejected"):
            write_json_atomic(path, {**saved, "local_task_id": request.local_task_id})
            raise OmniArtifactError(saved["rejected"])
        self._record_output_hash(request.output_path)
        metadata = saved.get("metadata") or {}
        if self.last_result_metadata["video_sha256"] != metadata.get("video_sha256"):
            raise GenerationProviderError("Previously accepted local_omni candidate has changed")
        self.last_result_metadata.update(metadata, reused_candidate=True)
        write_json_atomic(path, {**saved, "local_task_id": request.local_task_id})
        return True

    def _finish_job(self, request, *, record=False, rejected=None):
        """Only the owner of the accepted id can release its reservation."""
        path = self._pending_task_path(request.output_path)
        with json_update_lock(path):
            if not path.exists():
                return
            saved = json.loads(path.read_text(encoding="utf-8"))
            if (
                saved.get("provider_task_id") != self.last_result_metadata.get("provider_task_id")
                or saved.get("request_fingerprint") != self._fingerprint
                or saved.get("endpoint") != self.endpoint
                or saved.get("local_task_id") != request.local_task_id
                or saved.get("provider") != self.name.value
            ):
                raise GenerationProviderError("The pending local_omni job changed owners")
            if record and request.local_task_id is not None:
                write_json_atomic(
                    self._receipt_path(request),
                    {
                        "local_task_id": request.local_task_id,
                        "endpoint": self.endpoint,
                        "request_fingerprint": self._fingerprint,
                        "rejected": rejected,
                        "metadata": self.last_result_metadata,
                    },
                )
            path.unlink()

    def _submit_or_resume(self, client, request, files):
        # Bind recovery to the actual multipart payload, including the bytes
        # read before submission, even if the scene image is later replaced.
        fields = {key: part[1] for key, part in files.items()}
        if "input_reference" in fields:
            fields["input_reference"] = hashlib.sha256(fields["input_reference"]).hexdigest()
        fields.update(
            native_audio=bool(request.generate_audio), duration=float(request.duration_seconds)
        )
        fingerprint = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
        self._fingerprint = fingerprint
        path = self._pending_task_path(request.output_path)
        with json_update_lock(path):
            if path.exists():
                try:
                    saved = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise GenerationProviderError(
                        f"Cannot read pending video job at {path}"
                    ) from exc
                if (
                    not isinstance(saved, dict)
                    or saved.get("provider") != self.name.value
                    or saved.get("endpoint") != self.endpoint
                    or saved.get("request_fingerprint") != fingerprint
                ):
                    raise GenerationProviderError(
                        "Pending task belongs to a different video request"
                    )
                if saved.get("local_task_id") != request.local_task_id:
                    if (
                        saved.get("local_task_id") != request.resume_from_task_id
                        or request.resume_from_task_id is None
                    ):
                        raise GenerationProviderError(
                            "Another production task owns the pending local_omni job"
                        )
                    write_json_atomic(path, {**saved, "local_task_id": request.local_task_id})
                if not saved.get("provider_task_id"):
                    raise GenerationProviderError(
                        f"Unconfirmed local_omni submission. Check the worker before clearing {path}"
                    )
                self.last_result_metadata["resumed_pending_task"] = True
                return self._job_id(saved["provider_task_id"])
            if self._reuse_candidate(request, fingerprint):
                return None
            self._check_cancelled(request.cancellation_check)
            snapshot = {
                "provider": self.name.value,
                "endpoint": self.endpoint,
                "local_task_id": request.local_task_id,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "request_fingerprint": fingerprint,
                "request_options": {
                    "provider": self.name.value,
                    "request_mode": request.request_mode,
                    "native_audio": request.generate_audio,
                    "model": request.model,
                    "resolution": request.resolution,
                    "output_format": request.output_format,
                    "duration_seconds": request.duration_seconds,
                },
            }
            # POST is not idempotent. Persist intent first, including across a
            # crash or lost response between acceptance and receipt of the id.
            write_json_atomic(path, snapshot)
        self.last_result_metadata["provider_request_submitted"] = True
        try:
            response = client.post(self.endpoint, files=files, headers=self._headers())
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            self._finish_job(request)
            raise
        if response.status_code in {400, 401, 403, 404, 405, 413, 415, 422, 429}:
            self._finish_job(request)
        response.raise_for_status()
        data = self._parse_json_response(response, "video creation")
        job_id = self._job_id(data.get("id") if isinstance(data, dict) else None)
        self.last_result_metadata["provider_task_id"] = job_id
        try:
            write_json_atomic(path, {**snapshot, "provider_task_id": job_id})
        except OSError as exc:
            raise GenerationProviderError(
                f"Could not save accepted local_omni job {job_id}"
            ) from exc
        return job_id

    def _poll(self, client, job_id, request):
        url = f"{self.endpoint}/{job_id}"
        deadline = time.monotonic() + self.timeout
        for _ in range(self.max_polls):
            self._check_cancelled(request.cancellation_check)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            response = client.get(url, headers=self._headers(), timeout=min(30, remaining))
            # The upstream API returns a non-2xx VideoResponse on terminal failure.
            if response.status_code in {404, 410}:
                self._finish_job(request)
                raise GenerationProviderError(f"local_omni job {job_id} is no longer available")
            if response.is_error:
                try:
                    failure = response.json()
                except ValueError:
                    failure = None
                if not isinstance(failure, dict) or failure.get("status") != "failed":
                    response.raise_for_status()
                job = failure
            else:
                response.raise_for_status()
                job = self._parse_json_response(response, "video status")
            if not isinstance(job, dict) or job.get("id") != job_id:
                raise GenerationProviderError("Mismatched local_omni video id")
            state = job.get("status")
            self.last_result_metadata.update(
                provider_model=job.get("model"), provider_status=state, provider_task_status=state
            )
            if state in ("failed", "cancelled", "canceled"):
                self._finish_job(request)
                raise GenerationProviderError(
                    f"local_omni job {job_id} {state}: {job.get('error')}"
                )
            if job.get("model") != LTX_MODEL:
                raise GenerationProviderError("Unexpected local_omni model in video response")
            if state == "completed":
                return
            if state not in ("queued", "in_progress"):
                raise GenerationProviderError("Unexpected local_omni job status")
            self._report_progress(request.progress_callback, job.get("progress", 0), state)
            self._check_cancelled(request.cancellation_check)
            time.sleep(min(self.poll_interval, max(0, deadline - time.monotonic())))
        self._check_cancelled(request.cancellation_check)
        raise GenerationProviderError(f"local_omni job {job_id} timed out, retry to resume")

    def _download(self, client, job_id, request):
        output = Path(request.output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_name(f".{output.stem}.{uuid4().hex}.part.mp4")
        headers = {**self._headers(), "Accept": "video/mp4"}
        try:
            self._check_cancelled(request.cancellation_check)
            with client.stream(
                "GET", f"{self.endpoint}/{job_id}/content", headers=headers
            ) as response:
                response.raise_for_status()
                if response.headers.get("content-type", "").split(";")[0].lower() != "video/mp4":
                    raise OmniArtifactError("Expected local_omni MP4 content")
                with temporary.open("xb") as stream:
                    for block in response.iter_bytes(chunk_size=1024 * 1024):
                        self._check_cancelled(request.cancellation_check)
                        if stream.tell() + len(block) > 512 * 1024**2:
                            raise OmniArtifactError("local_omni video exceeds 512 MiB")
                        stream.write(block)
            if not request.generate_audio:
                self._remove_audio(temporary)
            try:
                self._validate_artifact(temporary, request)
            except GenerationProviderError as exc:
                raise OmniArtifactError(str(exc)) from exc
            self._record_output_hash(str(temporary))
            self._check_cancelled(request.cancellation_check)
            temporary.replace(output)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _remove_audio(path):
        # LTX returns sound even when the project explicitly opts out. Strip
        # it without re-encoding video, including when postprocess is disabled.
        muted = path.with_suffix(".silent.mp4")
        try:
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-i",
                    str(path),
                    "-map",
                    "0:v:0",
                    "-c:v",
                    "copy",
                    "-an",
                    str(muted),
                ],
                capture_output=True,
                check=True,
                timeout=120,
            )
            muted.replace(path)
        except subprocess.CalledProcessError as exc:
            raise OmniArtifactError("Cannot decode local_omni video") from exc
        except (subprocess.SubprocessError, OSError) as exc:
            raise GenerationProviderError("Cannot remove local_omni native audio") from exc
        finally:
            muted.unlink(missing_ok=True)

    def _validate_artifact(self, path, request):
        metrics = video_candidate_metrics(str(path))
        if metrics.get("status") != "available":
            raise GenerationProviderError("Cannot decode local_omni video")
        if (metrics["width"], metrics["height"]) != (request.width, request.height):
            raise GenerationProviderError("Unexpected local_omni video dimensions")
        expected_frames = ltx_frames(request.duration_seconds, request.fps)
        expected_duration = expected_frames / request.fps
        if (
            abs(metrics["fps"] - request.fps) > 0.01
            or metrics.get("video_frame_count") != expected_frames
            or abs((metrics.get("video_duration_seconds") or 0) - expected_duration)
            > 1 / request.fps
        ):
            raise GenerationProviderError("Unexpected local_omni frame rate or duration")
        if request.generate_audio and (
            not metrics.get("audio_present")
            or metrics.get("audio_video_start_delta_seconds") is None
        ):
            raise GenerationProviderError("Missing local_omni native audio or sync evidence")
        try:
            self._validate_native_temporal_quality(str(path), require_audio=request.generate_audio)
        except ValueError as exc:
            raise GenerationProviderError(f"Invalid local_omni video: {exc}") from exc
        self.last_result_metadata.update(
            video_width=metrics["width"],
            video_height=metrics["height"],
            video_codec=metrics.get("video_codec"),
            provider_duration_seconds=metrics["video_duration_seconds"],
            provider_fps=metrics["fps"],
            output_validation_status="passed",
        )

    def generate_video(self, request: VideoGenerationRequest) -> GenerationResult:
        self.last_result_metadata = {}
        self._ensure_configured()
        request = replace(request, model=request.model or LTX_MODEL)
        files = self._form(request)
        self.last_result_metadata.update(
            first_frame_review_requirements=list((request.shot_plan or {}).get("required_engine_capabilities") or []),
            local_video_model=omni_configuration_fingerprint(
                request.resolution, endpoint=self.endpoint, request_mode=request.request_mode,
            ),
            requested_model=request.model,
            requested_generate_audio=bool(request.generate_audio),
            requested_reference_audio=False,
            requested_duration_seconds=request.duration_seconds,
            requested_resolution=request.resolution,
            requested_num_frames=ltx_frames(request.duration_seconds, request.fps),
        )
        with httpx.Client(timeout=self.timeout, trust_env=False) as client:
            try:
                job_id = self._submit_or_resume(client, request, files)
                if job_id is None:
                    return GenerationResult(
                        self.name.value,
                        request.output_path,
                        "video",
                        dict(self.last_result_metadata),
                    )
                pending = self.last_result_metadata.get("resumed_pending_task")
                self.last_result_metadata.update(
                    provider_task_id=job_id, provider_request_submitted=True
                )
                self._report_progress(
                    request.progress_callback, 5, "resuming" if pending else "queued"
                )
                try:
                    self._poll(client, job_id, request)
                    self._download(client, job_id, request)
                except httpx.HTTPError:
                    self._check_cancelled(request.cancellation_check)
                    raise
            except OmniArtifactError as exc:
                if self.last_result_metadata.get("provider_task_id"):
                    self._finish_job(request, record=True, rejected=str(exc))
                raise
            except GenerationCancelledError:
                self._cancel_remote_task_if_supported(client, self._headers())
                if self.last_result_metadata.get("remote_cancel_requested"):
                    self._finish_job(request)
                raise
            except httpx.HTTPError as exc:
                raise GenerationProviderError(f"local_omni request failed: {exc}") from exc
        self._finish_job(request, record=True)
        self._report_progress(request.progress_callback, 99, "downloaded")
        return GenerationResult(
            self.name.value, request.output_path, "video", dict(self.last_result_metadata)
        )
