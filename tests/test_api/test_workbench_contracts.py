from tests.turnaround_fixture import reviewed_views
import io
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import ANY, Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.api.app import create_app
from src.api.auth import create_access_token, create_refresh_token
from src.database.models import Base, User, Project, Scene, Character, Task, ProjectStatus, TaskStatus
from src.database.session import get_db_session
from src.services.task_orchestrator import TaskOrchestrator
from src.utils.storage import storage_manager


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(storage_manager, "base_path", tmp_path / "storage")
    monkeypatch.setattr("src.services.task_orchestrator.settings.GENERATION_ALLOW_SVD_PRODUCTION_FALLBACK", True)
    monkeypatch.setattr("src.api.rate_limiter.get_redis_client", lambda: None)
    from src.services import character_service
    monkeypatch.setattr(character_service, "_character_manager", None)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    db = factory()
    db.add_all([User(id=i, username=f"user{i}", email=f"u{i}@example.com", hashed_password="test") for i in (1, 2)])
    db.add(Project(id=1, name="Owner project", theme="A letter", user_id=1, status=ProjectStatus.SCRIPT_GENERATED))
    db.flush()
    db.add(Scene(project_id=1, scene_number=1, visual_description="A sealed letter on a table", dialogue="Hello", image_path="old.png", video_path="old.mp4"))
    db.commit()
    app = create_app()
    def dependency():
        session = factory()
        try:
            yield session
        finally:
            session.close()
    app.dependency_overrides[get_db_session] = dependency
    with TestClient(app) as client:
        client.headers["Authorization"] = "Bearer " + create_access_token({"sub": "1"})
        yield client, db, tmp_path
    db.close()
    engine.dispose()


def test_project_crud_and_owner_isolation(setup):
    client, db, _ = setup
    assert client.get("/api/projects").json()["total"] == 1
    created = client.post("/api/projects", json={"name": "Another", "theme": "Drama"})
    assert created.status_code == 201
    pid = created.json()["id"]
    assert client.put(f"/api/projects/{pid}", json={"theme": "Changed"}).json()["theme"] == "Changed"
    assert client.delete(f"/api/projects/{pid}").status_code == 200
    client.headers["Authorization"] = "Bearer " + create_access_token({"sub": "2"})
    assert client.get("/api/projects").json()["total"] == 0
    for method, url in [("get", "/api/projects/1"), ("delete", "/api/projects/1"), ("post", "/api/projects/1/produce"), ("get", "/api/projects/1/generation-review"), ("get", "/api/projects/1/production-readiness"), ("get", "/api/projects/1/characters")]:
        assert getattr(client, method)(url).status_code == 404


def test_cancel_task_api_persists_request_when_broker_is_offline(setup, monkeypatch):
    client, db, _ = setup
    project = db.get(Project, 1)
    project.status = ProjectStatus.IN_PRODUCTION
    task = Task(project_id=1, celery_task_id="offline-cancel", status=TaskStatus.PENDING, total_steps=2)
    db.add(task)
    db.commit()
    revoke = Mock(side_effect=ConnectionError("broker offline"))
    monkeypatch.setattr("src.services.task_orchestrator.celery_app.control.revoke", revoke)
    events = []
    monkeypatch.setattr("src.services.task_orchestrator._broadcast_task_event", lambda _project, message: events.append(message))

    response = client.post("/api/tasks/offline-cancel/cancel")

    assert response.status_code == 200, response.text
    db.expire_all()
    assert task.status == TaskStatus.CANCELLED
    assert project.status == ProjectStatus.SCRIPT_GENERATED
    assert events[0]["task_id"] == "offline-cancel"
    assert events[0]["status"] == "cancelled"


def test_upload_bgm_stores_project_owned_audio(setup):
    client, _, root = setup
    response = client.post(
        "/api/projects/1/bgm",
        files={"file": ("tension.mp3", io.BytesIO(b"fake music"), "audio/mpeg")},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["filename"] == "tension.mp3"
    bgm_path = root / "storage" / "projects" / "1" / "music" / "bgm.mp3"
    assert payload["bgm_path"] == str(bgm_path)
    assert bgm_path.read_bytes() == b"fake music"


def test_upload_bgm_rejects_non_audio_extension(setup):
    client, _, _ = setup
    response = client.post(
        "/api/projects/1/bgm",
        files={"file": ("notes.txt", io.BytesIO(b"not music"), "text/plain")},
    )

    assert response.status_code == 400


def test_scene_save_invalidates_media_and_rejects_manual_completion(setup):
    client, db, root = setup
    project = db.query(Project).filter(Project.id == 1).one()
    alice = Character(project_id=1, name="Alice", description="lead")
    bob = Character(project_id=1, name="Bob", description="support")
    project.script = json.dumps({"scenes": [{"scene_number": 1, "characters": ["Alice", "Bob"]}]})
    db.add_all([alice, bob])
    scene_db = db.query(Scene).filter(Scene.project_id == 1, Scene.scene_number == 1).one()
    scene_db.image_prompt = "old prompt"
    scene_db.audio_duration = 2.5
    db.commit()
    quality_path = root / "storage" / "projects" / "1" / "scenes" / "1.quality.json"
    quality_path.parent.mkdir(parents=True, exist_ok=True)
    quality_path.write_text(json.dumps({"status": "passed", "scene": {"scene_number": 1}, "video_sha256": "old-video"}), encoding="utf-8")
    result = client.put("/api/projects/1/scenes/1", json={"visual_description": "Alice opens the letter", "dialogue": "Changed", "character_name": "Alice", "characters": ["Alice"]})
    assert result.status_code == 200
    scene = result.json()["scenes"][0]
    assert scene["visual_description"] == "Alice opens the letter"
    assert scene["image_path"] is None and scene["video_path"] is None
    assert db.query(Scene).filter(Scene.id == scene["id"]).one().image_prompt is None
    assert db.query(Scene).filter(Scene.id == scene["id"]).one().audio_duration is None
    assert json.loads(db.query(Project).filter(Project.id == 1).one().script)["scenes"][0]["characters"] == ["Alice"]
    review = client.get("/api/projects/1/generation-review")
    assert review.status_code == 200, review.text
    assert review.json()["reports"]["quality_scenes_1.quality"]["status"] == "stale"
    replacement = root / "replacement.mp4"
    replacement.write_bytes(b"replacement-video")
    scene_db.video_path = str(replacement)
    db.commit()
    quality_path.write_text(json.dumps({"status": "passed", "scene": {"scene_number": 1}, "video_sha256": "old-video"}), encoding="utf-8")
    replaced_review = client.get("/api/projects/1/generation-review")
    assert replaced_review.json()["reports"]["quality_scenes_1.quality"]["status"] == "stale"
    readiness = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})
    assert readiness.status_code == 200, readiness.text
    quality_check = readiness.json()["checks"]["project_generation_quality"]
    assert "quality_scenes_1.quality" in quality_check["stale_quality_reports"]
    assert any(item["code"] == "stale_scene_quality_evidence" for item in readiness.json()["warnings"])
    assert client.put("/api/projects/1", json={"status": "completed"}).status_code == 400


def test_scene_specification_roundtrip_and_removal(setup):
    client, db, _ = setup
    db.add(Character(project_id=1, name="Alice", description="lead"))
    db.commit()
    payload = {
        "visual_description": "Alice steps forward", "characters": ["Alice"],
        "shot_spec": {"camera_movement": "locked camera", "camera_intensity": "low",
                      "character_states": [{"character_name": "Alice", "emotion": "afraid"}]},
    }
    response = client.put("/api/projects/1/scenes/1", json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["scenes"][0]["shot_spec"]["camera_intensity"] == "low"
    response = client.get("/api/projects/1")
    assert response.json()["scenes"][0]["shot_spec"]["character_states"][0]["emotion"] == "afraid"
    payload.pop("shot_spec")
    assert client.put("/api/projects/1/scenes/1", json=payload).json()["scenes"][0]["shot_spec"] is not None
    payload["characters"] = []
    assert client.put("/api/projects/1/scenes/1", json=payload).status_code == 422
    payload["shot_spec"] = None
    assert client.put("/api/projects/1/scenes/1", json=payload).json()["scenes"][0]["shot_spec"] is None


def test_local_vlm_identity_score_only_allows_registered_reference(setup, monkeypatch):
    client, db, root = setup
    from src.services.character_identity_service import CharacterIdentityService

    spec = CharacterIdentityService().build_identity_spec("Alice", project_id=1)
    character = Character(project_id=1, name="Alice", visual_description=json.dumps(spec))
    db.add(character)
    db.commit()
    reference = root / "storage" / "characters" / "1" / str(character.id) / "reference_1.png"
    reference.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 64), "blue").save(reference)

    monkeypatch.setattr(
        "src.api.routes.characters.GenerationReviewService.observe_character_identity",
        lambda _self, _path, _expected: {"observed_spec": {field: spec[field] for field in ("eyes", "nose", "mouth")}, "evidence": "eyes nose and mouth remain visibly aligned"},
    )
    response = client.post(
        f"/api/projects/1/characters/{character.id}/identity-score-image",
        json={"reference_path": str(reference)},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "needs_review"
    assert payload["scores"]["eyes"]["score"] == 5
    assert payload["image_sha256"]
    rejected = client.post(
        f"/api/projects/1/characters/{character.id}/identity-score-image",
        json={"reference_path": str(root / "outside.png")},
    )
    assert rejected.status_code == 422


def test_scene_specification_rejects_invisible_character_state(setup):
    client, _, _ = setup
    result = client.put("/api/projects/1/scenes/1", json={
        "visual_description": "Empty rooftop", "characters": [],
        "shot_spec": {"character_states": [{"character_name": "Alice"}]},
    })
    assert result.status_code == 422


def test_freeze_continuity_assets_returns_project_scoped_contract(setup):
    client, _, _ = setup
    saved = client.put("/api/projects/1/scenes/1", json={
        "visual_description": "A sealed letter rests by the window",
        "characters": [],
        "shot_spec": {
            "continuity_assets": [{
                "asset_id": "prop:letter", "kind": "prop",
                    "start_state": {"location": "window table"},
                    "end_state": {"location": "window table"},
            }],
        },
    })
    assert saved.status_code == 200, saved.text

    frozen = client.post("/api/projects/1/freeze-continuity-assets", json={"notes": "approved letter state"})

    assert frozen.status_code == 200, frozen.text
    assert frozen.json()["status"] == "frozen"
    assert frozen.json()["asset_pack"]["asset_ids"] == ["prop:letter"]


def test_scene_save_rejects_unknown_visible_character(setup):
    client, db, _ = setup
    db.add(Character(project_id=1, name="Alice", description="lead"))
    db.commit()
    result = client.put(
        "/api/projects/1/scenes/1",
        json={
            "visual_description": "Alice looks at the door",
            "character_name": "Alice",
            "characters": ["Alice", "Unknown"],
        },
    )
    assert result.status_code == 422
    assert "Unknown" in result.json()["detail"]


def test_repair_script_uses_story_review_before_visual_generation(setup, monkeypatch):
    client, db, _ = setup
    project = db.query(Project).filter(Project.id == 1).one()
    project.script = json.dumps({
        "script": "A weak story",
        "characters": [],
        "scenes": [],
    }, ensure_ascii=False)
    db.commit()
    repaired = {
        "script": "A stronger story",
        "characters": [{"name": "A", "description": "lead"}],
        "scenes": [{"scene_number": 1, "description": "A visible threat", "dialogue": "Run", "speaker": "A"}],
    }
    fake_generator = Mock()
    fake_generator.repair_script_for_review.return_value = (repaired, {"status": "passed", "average": 4.5})
    monkeypatch.setattr("src.api.routes.projects.ScriptGenerator", lambda _db: fake_generator)
    monkeypatch.setattr("src.api.routes.projects.require_passed", lambda _report: None)

    response = client.post("/api/projects/1/repair-script")

    assert response.status_code == 200, response.text
    fake_generator.repair_script_for_review.assert_called_once()
    parsed = fake_generator.repair_script_for_review.call_args.kwargs["parsed_script"]
    assert parsed["scenes"][0]["description"] == "A sealed letter on a table"
    fake_generator._save_script_to_db.assert_called_once()
    assert fake_generator._save_script_to_db.call_args.args[0].id == project.id
    assert fake_generator._save_script_to_db.call_args.args[1] == repaired
    assert response.json()["script"] == json.dumps(repaired, ensure_ascii=False)


def test_production_id_persistence_duplicate_submission_status_cancel(setup, monkeypatch):
    client, db, _ = setup
    submitted = []
    def build(self, project_id, task_id, *args, **kwargs):
        identifier = str(uuid4())
        def publish():
            record = self.db.query(Task).filter(Task.id == task_id).one()
            assert record.celery_task_id == identifier
            assert record.project.status == ProjectStatus.IN_PRODUCTION
            record.status = TaskStatus.RUNNING
            self.db.commit()
            submitted.append(task_id)
        return SimpleNamespace(freeze=lambda: SimpleNamespace(id=identifier), apply_async=publish)
    monkeypatch.setattr(TaskOrchestrator, "_build_task_chain", build)
    result = client.post("/api/projects/1/produce", json={"draft": True})
    assert result.status_code == 200, result.text
    identifier = result.json()["task_id"]
    assert len(identifier) == 36 and submitted
    assert client.get(f"/api/tasks/{identifier}/status").json()["status"] == "running"
    assert client.get("/api/projects/1/production-task").json()["celery_task_id"] == identifier
    assert client.post("/api/projects/1/produce", json={"draft": True}).status_code == 409
    assert client.put("/api/projects/1/scenes/1", json={"visual_description": "edit"}).status_code == 409
    monkeypatch.setattr("src.services.task_orchestrator.celery_app.control.revoke", Mock())
    assert client.post(f"/api/tasks/{identifier}/cancel").status_code == 200
    assert client.get(f"/api/tasks/{identifier}/status").json()["status"] == "cancelled"


def test_broker_failure_sets_failed(setup, monkeypatch):
    client, db, _ = setup
    chain = Mock()
    chain.freeze.return_value.id = str(uuid4())
    chain.apply_async.side_effect = RuntimeError("broker offline")
    monkeypatch.setattr(TaskOrchestrator, "_build_task_chain", lambda *a, **k: chain)
    assert client.post("/api/projects/1/produce", json={"draft": True}).status_code == 500
    latest = client.get("/api/projects/1/production-task").json()
    assert latest["status"] == "failed" and "broker offline" in latest["error_message"]
    assert client.get("/api/projects/1").json()["status"] == "failed"


def test_corrupt_production_progress_sidecar_falls_back_to_task_state(setup):
    client, db, root = setup
    task = Task(
        project_id=1,
        celery_task_id="corrupt-progress-task",
        status=TaskStatus.FAILED,
        total_steps=4,
        error_message="worker stopped",
    )
    db.add(task)
    db.commit()
    sidecar = root / "storage" / "projects" / "1" / "production_progress.json"
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text("{not-json", encoding="utf-8")

    response = client.get("/api/projects/1/production-task")

    assert response.status_code == 200
    assert response.json()["status"] == "failed"


def test_production_engine_block_returns_actionable_400(setup, monkeypatch):
    client, db, _ = setup
    monkeypatch.setattr("src.services.task_orchestrator.settings.GENERATION_ALLOW_SVD_PRODUCTION_FALLBACK", False)
    monkeypatch.setattr(
        "src.services.task_orchestrator.ProductionReadinessService",
        lambda _db: Mock(build_report=Mock(return_value={"status": "ready", "action_items": []})),
    )
    monkeypatch.setattr(
        "src.services.task_orchestrator.preflight_production_video_engine",
        lambda: {"status": "production_not_ready", "action_items": ["configure ComfyUI video workflow"]},
    )

    response = client.post("/api/projects/1/produce")

    assert response.status_code == 400
    assert "Production video engine is not ready" in response.json()["detail"]
    assert "configure ComfyUI video workflow" in response.json()["detail"]


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (
            {"provider": "seedance_api", "model": "doubao-seedance-1-0-pro-250528", "request_mode": "edit"},
            "does not support edit",
        ),
        (
            {"provider": "seedance_api", "model": "doubao-seedance-2-5-260628", "resolution": "4k"},
            "does not support 4k",
        ),
        (
            {"provider": "seedance_api", "model": "doubao-seedance-2-0-260128", "duration_seconds": 30},
            "duration must be between 4 and 15",
        ),
        (
            {
                "provider": "seedance_api",
                "model": "doubao-seedance-2-5-260628",
                "request_mode": "edit",
                "duration_seconds": 5,
            },
            "edit/extend tasks require automatic duration",
        ),
    ],
)
def test_produce_rejects_incompatible_native_seedance_override(setup, monkeypatch, payload, message):
    client, _, _ = setup
    monkeypatch.setenv("GENERATION_PROVIDER", "seedance_api")
    monkeypatch.setenv("SEEDANCE_ENDPOINT", "https://ark.cn-beijing.volcengine.com/api/v3/contents/generations/tasks")
    monkeypatch.setenv("SEEDANCE_API_FORMAT", "ark_v3")

    response = client.post("/api/projects/1/produce", json=payload)

    assert response.status_code == 422
    assert message in response.json()["detail"]


def test_short_drama_scene_count_block_returns_actionable_400(setup, monkeypatch):
    client, db, _ = setup
    monkeypatch.setattr("src.services.task_orchestrator.settings.GENERATION_ALLOW_SVD_PRODUCTION_FALLBACK", False)
    monkeypatch.setattr(
        "src.services.task_orchestrator.ProductionReadinessService",
        lambda _db: Mock(build_report=Mock(return_value={"status": "ready", "action_items": []})),
    )
    monkeypatch.setattr(
        "src.services.task_orchestrator.preflight_production_video_engine",
        lambda: {"status": "ready_for_production_video_test", "action_items": []},
    )

    response = client.post("/api/projects/1/produce")

    assert response.status_code == 400
    assert "at least 16 atomic scenes" in response.json()["detail"]
    assert "current project has 1" in response.json()["detail"]


def test_produce_blocks_when_production_readiness_needs_review(setup, monkeypatch):
    client, db, _ = setup
    monkeypatch.setattr("src.services.task_orchestrator.settings.GENERATION_ALLOW_SVD_PRODUCTION_FALLBACK", False)
    monkeypatch.setattr(
        "src.services.task_orchestrator.ProductionReadinessService",
        lambda _db: Mock(build_report=Mock(return_value={
            "status": "needs_review",
            "action_items": ["Run real GPU validation samples.", "Resolve manual clip review."],
        })),
    )

    response = client.post("/api/projects/1/produce")

    assert response.status_code == 400
    assert "Production readiness is not ready" in response.json()["detail"]
    assert "Run real GPU validation samples" in response.json()["detail"]


def test_repair_scene_keyframe_creates_targeted_task(setup, monkeypatch):
    client, db, _ = setup
    workflow = Mock()
    workflow.freeze.return_value.id = "repair-task-id"
    generate = Mock(return_value=Mock(name="image-signature"))
    video = Mock(return_value=Mock(name="video-signature"))
    review = Mock(return_value=Mock(name="review-signature"))
    build_chain = Mock(return_value=workflow)
    monkeypatch.setattr("src.services.task_orchestrator.generate_image_task.si", generate)
    monkeypatch.setattr("src.services.task_orchestrator.generate_video_task.si", video)
    monkeypatch.setattr("src.services.task_orchestrator.review_generation_task.si", review)
    monkeypatch.setattr("src.services.task_orchestrator.chain", build_chain)
    monkeypatch.setattr(
        "src.services.task_orchestrator.ProductionWorkflowProfileService",
        lambda provider: Mock(validate_profile=Mock(return_value={"status": "valid"})),
    )

    response = client.post(
        "/api/projects/1/repair-scene",
        json={"scene_number": 1, "action": "refine_face_aesthetic_detail"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["task_id"] == "repair-task-id"
    assert generate.call_args.kwargs["repair_action"] == "refine_face_aesthetic_detail"
    video.assert_called_once()
    assert video.call_args.args[:3] == (1, 1, ANY)
    assert video.call_args.kwargs["sequence_level_multi_shot"] is False
    assert video.call_args.kwargs["draft"] is False
    review.assert_called_once_with(1, ANY)
    scene = db.query(Scene).filter(Scene.project_id == 1, Scene.scene_number == 1).one()
    assert scene.image_path is None and scene.video_path is None
    workflow.apply_async.assert_called_once()


def test_repair_scene_identity_lock_creates_keyframe_task(setup, monkeypatch):
    client, db, _ = setup
    workflow = Mock()
    workflow.freeze.return_value.id = "identity-repair-task-id"
    generate = Mock(return_value=Mock(name="image-signature"))
    video = Mock(return_value=Mock(name="video-signature"))
    review = Mock(return_value=Mock(name="review-signature"))
    build_chain = Mock(return_value=workflow)
    monkeypatch.setattr("src.services.task_orchestrator.generate_image_task.si", generate)
    monkeypatch.setattr("src.services.task_orchestrator.generate_video_task.si", video)
    monkeypatch.setattr("src.services.task_orchestrator.review_generation_task.si", review)
    monkeypatch.setattr("src.services.task_orchestrator.chain", build_chain)
    monkeypatch.setattr(
        "src.services.task_orchestrator.ProductionWorkflowProfileService",
        lambda provider: Mock(validate_profile=Mock(return_value={"status": "valid"})),
    )

    response = client.post(
        "/api/projects/1/repair-scene",
        json={"scene_number": 1, "action": "regenerate_keyframe_with_identity_lock"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["task_id"] == "identity-repair-task-id"
    assert generate.call_args.kwargs["repair_action"] == "regenerate_keyframe_with_identity_lock"
    video.assert_called_once()
    assert video.call_args.args[:3] == (1, 1, ANY)
    assert video.call_args.kwargs["sequence_level_multi_shot"] is False
    assert video.call_args.kwargs["draft"] is False
    review.assert_called_once_with(1, ANY)
    scene = db.query(Scene).filter(Scene.project_id == 1, Scene.scene_number == 1).one()
    assert scene.image_path is None and scene.video_path is None
    workflow.apply_async.assert_called_once()


def test_repair_scene_blocks_when_workflow_profile_not_valid(setup, monkeypatch):
    client, db, _ = setup
    monkeypatch.setattr(
        "src.services.task_orchestrator.ProductionWorkflowProfileService",
        lambda provider: Mock(validate_profile=Mock(return_value={
            "status": "blocked",
            "missing": ["production_quality_budget"],
            "stale": [],
            "missing_capabilities": ["face_repair"],
        })),
    )

    response = client.post(
        "/api/projects/1/repair-scene",
        json={"scene_number": 1, "action": "refine_prompt_composition"},
    )

    assert response.status_code == 400
    assert "workflow profile" in response.json()["detail"]
    assert "production_quality_budget" in response.json()["detail"]
    assert "face_repair" in response.json()["detail"]


def test_repair_scene_rejects_non_executable_action(setup):
    client, db, _ = setup

    response = client.post(
        "/api/projects/1/repair-scene",
        json={"scene_number": 1, "action": "split_scene"},
    )

    assert response.status_code == 400
    assert "拆" in response.json()["detail"]


def test_repair_queue_auto_dry_run_prioritizes_image_and_dedupes_scene(setup):
    client, db, _ = setup
    project_root = storage_manager.get_project_path(1)
    report_root = project_root / "images"
    report_root.mkdir(parents=True, exist_ok=True)
    (report_root / "scene_1.quality.json").write_text(json.dumps({
        "status": "needs_review",
        "repair_queue": [
            {
                "scene_number": 1,
                "priority": "high",
                "stage": "video",
                "action": "lower_motion_and_regenerate_video",
                "execution": "auto",
            },
            {
                "scene_number": 1,
                "priority": "high",
                "stage": "image",
                "action": "regenerate_keyframe_with_identity_lock",
                "execution": "auto",
            },
            {
                "priority": "high",
                "stage": "image",
                "action": "refine_face_aesthetic_detail",
                "execution": "auto",
            },
        ],
    }), encoding="utf-8")

    response = client.post(
        "/api/projects/1/repair-queue/auto",
        json={"dry_run": True, "max_actions": 5},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "planned"
    assert payload["submitted"] == []
    assert payload["considered"][0]["action"] == "regenerate_keyframe_with_identity_lock"
    assert any(item["reason"] == "scene_already_selected" for item in payload["skipped"])
    assert any(item["reason"] == "missing_scene_number" for item in payload["skipped"])
    assert db.query(Task).count() == 0
    assert not (project_root / "repair_attempts.json").exists()

    for _ in range(3):
        preview = client.post(
            "/api/projects/1/repair-queue/auto",
            json={"dry_run": True, "max_actions": 5},
        )
        assert preview.status_code == 200
        assert preview.json()["status"] == "planned"
        assert preview.json()["considered"] == payload["considered"]
    assert not (project_root / "repair_attempts.json").exists()


def test_repair_queue_auto_ready_preview_preserves_retry_history(setup, monkeypatch):
    from src.services.repair_budget import RepairBudget

    client, _db, _ = setup
    budget = RepairBudget(1)
    budget.record([{"scene_number": 1, "action": "repair", "reason": "flicker"}])
    original = budget.path.read_bytes()
    monkeypatch.setattr(
        "src.api.routes.projects._build_generation_review",
        lambda *args: {"summary": {"status": "ready", "repair_queue": {}}},
    )

    response = client.post("/api/projects/1/repair-queue/auto", json={"dry_run": True})

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "no_auto_actions"
    assert budget.path.read_bytes() == original


def test_repair_queue_auto_submits_batch_repair_tasks(setup, monkeypatch):
    client, db, _ = setup
    db.add(Scene(project_id=1, scene_number=2, visual_description="A close-up reaction", dialogue="Wait"))
    db.commit()
    project_root = storage_manager.get_project_path(1)
    report_root = project_root / "images"
    report_root.mkdir(parents=True, exist_ok=True)
    (report_root / "scene_1.quality.json").write_text(json.dumps({
        "status": "needs_review",
        "repair_queue": [
            {
                "scene_number": 1,
                "priority": "high",
                "stage": "image",
                "action": "regenerate_keyframe_with_identity_lock",
                "execution": "auto",
            },
            {
                "scene_number": 2,
                "priority": "medium",
                "stage": "image",
                "action": "refine_face_aesthetic_detail",
                "execution": "auto",
            },
        ],
    }), encoding="utf-8")
    submitted = []

    def fake_create_repair_batch_task(self, project_id, items):
        celery_task_id = "repair-batch"
        self.db.add(Task(
            project_id=project_id,
            celery_task_id=celery_task_id,
            status=TaskStatus.PENDING,
            progress=0.0,
            total_steps=1,
            current_step=0,
        ))
        self.db.commit()
        submitted.extend((item["scene_number"], item["action"]) for item in items)
        return celery_task_id

    monkeypatch.setattr(TaskOrchestrator, "create_repair_batch_task", fake_create_repair_batch_task)

    response = client.post(
        "/api/projects/1/repair-queue/auto",
        json={"max_actions": 10},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "submitted"
    assert [item["task_id"] for item in payload["submitted"]] == [
        "repair-batch",
        "repair-batch",
    ]
    assert payload["cycle_id"]
    history = json.loads((storage_manager.get_project_path(1) / "reviews" / "repair_cycles.json").read_text(encoding="utf-8"))
    assert history["cycles"][0]["status"] == "submitted"
    assert submitted == [
        (1, "regenerate_keyframe_with_identity_lock"),
        (2, "refine_face_aesthetic_detail"),
    ]


def test_repair_queue_auto_rejects_manual_action_filter(setup):
    client, _db, _ = setup

    response = client.post(
        "/api/projects/1/repair-queue/auto",
        json={"action": "manual_review", "dry_run": True},
    )

    assert response.status_code == 400
    assert "不可自动执行" in response.json()["detail"]


def test_repair_queue_auto_submits_static_video_motion_floor_repair(setup, monkeypatch):
    client, db, _ = setup
    project_root = storage_manager.get_project_path(1)
    report_root = project_root / "videos"
    report_root.mkdir(parents=True, exist_ok=True)
    (report_root / "scene_1.quality.json").write_text(json.dumps({
        "status": "needs_review",
        "repair_queue": [
            {
                "scene_number": 1,
                "priority": "high",
                "stage": "video",
                "action": "increase_motion_and_regenerate_video",
                "execution": "auto",
                "reason": "video motion too static or frozen",
            }
        ],
    }), encoding="utf-8")
    submitted = []

    def fake_create_scene_repair_task(self, project_id, scene_number, action):
        celery_task_id = f"repair-{scene_number}-{action}"
        self.db.add(Task(
            project_id=project_id,
            celery_task_id=celery_task_id,
            status=TaskStatus.PENDING,
            progress=0.0,
            total_steps=1,
            current_step=0,
        ))
        self.db.commit()
        submitted.append((scene_number, action))
        return celery_task_id

    monkeypatch.setattr(TaskOrchestrator, "create_scene_repair_task", fake_create_scene_repair_task)

    response = client.post(
        "/api/projects/1/repair-queue/auto",
        json={"max_actions": 10},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "submitted"
    assert payload["submitted"][0]["task_id"] == "repair-1-increase_motion_and_regenerate_video"
    assert payload["submitted"][0]["action"] == "increase_motion_and_regenerate_video"
    assert submitted == [(1, "increase_motion_and_regenerate_video")]


def test_quality_loop_plan_exposes_next_repair_cycle(setup):
    client, db, _ = setup
    report_root = storage_manager.get_project_path(1) / "images"
    report_root.mkdir(parents=True, exist_ok=True)
    (report_root / "scene_1.quality.json").write_text(json.dumps({
        "status": "needs_review",
        "repair_queue": [
            {
                "scene_number": 1,
                "priority": "high",
                "stage": "image",
                "action": "regenerate_keyframe_with_identity_lock",
                "execution": "auto",
            }
        ],
    }), encoding="utf-8")

    response = client.get("/api/projects/1/quality-loop/plan")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["summary_status"] == "blocked"
    assert payload["plan"]["status"] == "can_auto_repair"
    assert payload["plan"]["selected"][0]["action"] == "regenerate_keyframe_with_identity_lock"
    assert payload["quality_scorecard"]["status"] == "needs_repair"
    assert payload["quality_scorecard"]["next_focus"]["dimension"] == "identity"


def test_quality_loop_plan_filters_requested_auto_action(setup):
    client, _db, _ = setup
    report_root = storage_manager.get_project_path(1) / "videos"
    report_root.mkdir(parents=True, exist_ok=True)
    (report_root / "scene_1.quality.json").write_text(json.dumps({
        "status": "needs_review",
        "repair_queue": [
            {
                "scene_number": 1,
                "priority": "high",
                "stage": "video",
                "action": "lower_motion_and_regenerate_video",
                "execution": "auto",
            },
            {
                "scene_number": 2,
                "priority": "high",
                "stage": "video",
                "action": "regenerate_video_with_performance_direction",
                "execution": "auto",
            },
        ],
    }), encoding="utf-8")

    response = client.get(
        "/api/projects/1/quality-loop/plan",
        params={"action": "lower_motion_and_regenerate_video"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert [item["action"] for item in payload["plan"]["selected"]] == [
        "lower_motion_and_regenerate_video"
    ]


def test_quality_loop_plan_rejects_manual_action_filter(setup):
    client, _db, _ = setup

    response = client.get(
        "/api/projects/1/quality-loop/plan",
        params={"action": "manual_review"},
    )

    assert response.status_code == 400
    assert "不可自动执行" in response.json()["detail"]


def test_production_readiness_warns_when_project_generation_repair_queue_is_not_empty(setup):
    client, db, _ = setup
    report_root = storage_manager.get_project_path(1) / "images"
    report_root.mkdir(parents=True, exist_ok=True)
    (report_root / "scene_1.quality.json").write_text(json.dumps({
        "status": "needs_review",
        "repair_queue": [
            {
                "scene_number": 1,
                "priority": "high",
                "stage": "image",
                "action": "regenerate_keyframe_with_identity_lock",
                "execution": "auto",
                "recommendation": "Lock face and wardrobe before regenerating.",
            }
        ],
    }), encoding="utf-8")

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    quality = payload["checks"]["project_generation_quality"]
    assert quality["status"] == "can_auto_repair"
    assert quality["repair_queue_total"] == 1
    assert quality["selected_auto_repairs"][0]["action"] == "regenerate_keyframe_with_identity_lock"
    assert quality["quality_scorecard"]["status"] == "needs_repair"
    assert quality["quality_scorecard"]["next_focus"]["dimension"] == "identity"
    assert any(item["code"] == "project_generation_repair_queue_not_empty" for item in payload["warnings"])


def test_production_readiness_reports_scene_and_review_gaps(setup, monkeypatch):
    client, db, _ = setup
    monkeypatch.setattr("src.services.production_readiness.settings.GENERATION_ALLOW_SVD_PRODUCTION_FALLBACK", False)

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "blocked"
    assert payload["checks"]["script"]["scene_count"] == 1
    assert payload["checks"]["visual_format"]["status"] == "mobile_short_drama"
    assert any(item["code"] == "too_few_atomic_scenes" for item in payload["blockers"])
    assert not any(item["code"] == "image_review_not_required" for item in payload["blockers"])
    assert not any(item["code"] == "video_review_not_required" for item in payload["blockers"])
    assert not any(item["code"] == "non_mobile_short_drama_format" for item in payload["blockers"])
    assert payload["checks"]["image_postprocess"] == {
        "backend": None,
        "workflow_sha256": "",
        "required": False,
        "configured": False,
        "timeout_seconds": 1800,
        "command_sha256": "",
    }
    assert any(item["code"] == "image_postprocess_not_required" for item in payload["blockers"])
    assert any(item["code"] == "image_postprocess_not_configured" for item in payload["blockers"])
    assert any(item["code"] == "workflow_profile_not_ready" for item in payload["blockers"])
    assert any(item["code"] == "missing_visual_style_asset_pack" for item in payload["blockers"])
    assert "video_engine" not in payload["checks"]


def test_visual_style_freeze_clears_readiness_visual_style_blocker(setup):
    client, _, _ = setup

    before = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False}).json()
    assert before["checks"]["visual_style"]["status"] == "missing"
    assert any(item["code"] == "missing_visual_style_asset_pack" for item in before["blockers"])

    frozen = client.post(
        "/api/projects/1/freeze-visual-style",
        json={
            "style_prompt": "consistent premium red-and-teal short drama look",
            "negative_prompt": "random color grade",
            "notes": "approved look bible",
        },
    )
    assert frozen.status_code == 200, frozen.text
    assert frozen.json()["status"] == "frozen"
    before_voice = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False}).json()
    assert before_voice["checks"]["characters"]["missing_voice_profiles"] == []
    assert frozen.json()["asset_pack"]["style_prompt"] == "consistent premium red-and-teal short drama look"

    after = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False}).json()
    assert after["checks"]["visual_style"]["status"] == "valid"
    assert not any(item["code"] == "missing_visual_style_asset_pack" for item in after["blockers"])


def test_workflow_profile_freeze_clears_readiness_workflow_profile_blocker(setup, monkeypatch):
    client, _, path = setup
    image = path / "image_workflow.json"
    reference = path / "reference_workflow.json"
    video = path / "video_workflow.json"
    profile = path / "production_workflow_profile.json"
    image.write_text(
        '{"1":{"class_type":"KSampler"},"2":{"class_type":"ControlNetApply"},'
        '"3":{"class_type":"OpenPosePreprocessor"},"4":{"class_type":"ZoeDepthPreprocessor"},'
        '"5":{"class_type":"FaceDetailer"},"6":{"class_type":"ImageUpscaleWithModel"},'
            '"7":{"class_type":"SaveImage","inputs":{"spatial_plan":"{spatial_plan_json}",'
            '"spatial_references":"{spatial_control_references_json}",'
            '"spatial_contract":"{spatial_asset_pack_json}"}}}',
        encoding="utf-8",
    )
    reference.write_text('{"1":{"class_type":"IPAdapterFaceID"},"2":{"class_type":"SaveImage"}}', encoding="utf-8")
    video.write_text(
        '{"1":{"class_type":"LoadImage","inputs":{"image":"{reference_image}"}},'
            '"2":{"class_type":"LoadImage","inputs":{"image":"{last_frame}"}},'
            '"2b":{"class_type":"LoadImage","inputs":{"image":"{continuity_reference_image}"}},'
            '"2c":{"class_type":"ReferenceStack","inputs":{"images":"{reference_images_json}"}},'
        '"3":{"class_type":"CLIPTextEncode","inputs":{"text":"{prompt}"}},'
        '"3b":{"class_type":"CLIPTextEncode","inputs":{"text":"{negative_prompt}"}},'
        '"3c":{"class_type":"EmptyLatentVideo","inputs":{"width":"{width}",'
        '"height":"{height}","length":"{num_frames}"}},'
        '"4":{"class_type":"VideoQualitySwitch","inputs":{"quality_mode":"{quality_mode}",'
        '"repair_action":"{repair_action}","pipeline":"{quality_pipeline_json}",'
        '"spatial_plan":"{spatial_plan_json}","spatial_references":"{spatial_control_references_json}",'
        '"spatial_contract":"{spatial_asset_pack_json}"}},'
        '"5":{"class_type":"SVD_img2vid_Conditioning"},'
        '"5b":{"class_type":"KSampler","inputs":{"seed":"{seed}"}},'
        '"6":{"class_type":"VHS_VideoCombine","inputs":{"fps":"{fps}",'
        '"filename_prefix":"{output_prefix}"}}}',
        encoding="utf-8",
    )
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_WORKFLOW_PATH", str(image))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_VIDEO_WORKFLOW_PATH", str(video))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_REFERENCE_WORKFLOW_PATH", str(reference))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_MULTI_REFERENCE_WORKFLOW_PATH", "")
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_PRODUCTION_PROFILE_PATH", str(profile))

    before = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False}).json()
    assert before["checks"]["workflow_profile"]["status"] == "missing"
    assert any(item["code"] == "workflow_profile_not_ready" for item in before["blockers"])

    frozen = client.post("/api/projects/workflow-profile/freeze", json={"notes": "approved"})
    assert frozen.status_code == 200, frozen.text
    assert frozen.json()["status"] == "approved"
    assert "reference" in frozen.json()["profile"]["required_workflows"]
    assert frozen.json()["profile"]["video_workflow_contract"]["missing_groups"] == []

    after = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False}).json()
    assert after["checks"]["workflow_profile"]["status"] == "valid"
    pipeline = after["checks"]["workflow_profile"]["image_quality_pipeline"]
    assert "face_detail" in pipeline["required_stages"]
    assert "upscale" in pipeline["covered_stages"]
    assert pipeline["missing_stages"] == []
    video_contract = after["checks"]["workflow_profile"]["video_quality_contract"]
    assert video_contract["missing_groups"] == []
    assert video_contract["groups"]["quality_pipeline"] is True
    assert not any(item["code"] == "workflow_profile_not_ready" for item in after["blockers"])


def test_production_readiness_reports_video_workflow_quality_contract_gaps(setup, monkeypatch):
    client, _, path = setup
    image = path / "image_workflow.json"
    reference = path / "reference_workflow.json"
    video = path / "video_workflow.json"
    profile = path / "production_workflow_profile.json"
    image.write_text(
        '{"1":{"class_type":"KSampler"},"2":{"class_type":"ControlNetApply"},'
        '"3":{"class_type":"OpenPosePreprocessor"},"4":{"class_type":"ZoeDepthPreprocessor"},'
        '"5":{"class_type":"FaceDetailer"},"6":{"class_type":"ImageUpscaleWithModel"},'
        '"7":{"class_type":"SaveImage"}}',
        encoding="utf-8",
    )
    reference.write_text('{"1":{"class_type":"IPAdapterFaceID"},"2":{"class_type":"SaveImage"}}', encoding="utf-8")
    video.write_text(
        '{"1":{"class_type":"LoadImage"},"2":{"class_type":"LoadImage"},'
        '"3":{"class_type":"SVD_img2vid_Conditioning"},"4":{"class_type":"VHS_VideoCombine"}}',
        encoding="utf-8",
    )
    profile.write_text(
        '{"status":"approved","workflow_paths":{},"workflow_hashes":{},'
        '"capabilities":{"character_identity":true},"quality_gates":{}}',
        encoding="utf-8",
    )
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_WORKFLOW_PATH", str(image))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_VIDEO_WORKFLOW_PATH", str(video))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_REFERENCE_WORKFLOW_PATH", str(reference))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_PRODUCTION_PROFILE_PATH", str(profile))

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    contract = payload["checks"]["workflow_profile"]["video_quality_contract"]
    assert set(contract["missing_groups"]) == {
        "end_frame", "fps", "frame_count", "height", "negative_prompt",
        "output_prefix", "positive_prompt", "reference", "seed", "width",
    }
    image_contract = payload["checks"]["workflow_profile"]["image_spatial_contract"]
    assert set(image_contract["missing_groups"]) == {"spatial_asset_contract", "spatial_control_references", "spatial_plan"}
    blocker = next(item for item in payload["blockers"] if item["code"] == "workflow_profile_not_ready")
    assert "video_placeholders=" in blocker["message"]
    assert "image_spatial_placeholders=" in blocker["message"]


def test_production_readiness_accepts_vertical_mobile_format(setup, monkeypatch):
    client, _, _ = setup
    monkeypatch.setattr("src.services.production_readiness.settings.GENERATION_WIDTH", 768)
    monkeypatch.setattr("src.services.production_readiness.settings.GENERATION_HEIGHT", 1344)

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["checks"]["visual_format"]["status"] == "mobile_short_drama"
    assert not any(item["code"] == "non_mobile_short_drama_format" for item in payload["warnings"])


def test_production_readiness_blocks_draft_media_fallback_env(setup, monkeypatch):
    client, _, _ = setup
    monkeypatch.setenv("ENABLE_DRAFT_MEDIA_FALLBACK", "true")

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["checks"]["draft_media_fallback"]["enabled"] is True
    assert any(item["code"] == "draft_media_fallback_enabled" for item in payload["blockers"])


def test_production_readiness_blocks_non_mobile_format(setup, monkeypatch):
    client, _, _ = setup
    monkeypatch.setattr("src.services.production_readiness.settings.GENERATION_WIDTH", 1344)
    monkeypatch.setattr("src.services.production_readiness.settings.GENERATION_HEIGHT", 768)

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["checks"]["visual_format"]["status"] == "not_vertical"
    assert any(item["code"] == "non_mobile_short_drama_format" for item in payload["blockers"])


def test_production_readiness_blocks_disabled_local_review_requirements(setup, monkeypatch):
    client, _, _ = setup
    monkeypatch.setattr("src.services.production_readiness.settings.GENERATION_REQUIRE_IMAGE_REVIEW", False)
    monkeypatch.setattr("src.services.production_readiness.settings.GENERATION_REQUIRE_VIDEO_REVIEW", False)

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert any(item["code"] == "image_review_not_required" for item in payload["blockers"])
    assert any(item["code"] == "video_review_not_required" for item in payload["blockers"])


def test_production_readiness_probes_llama_cpp_reviewer_models(monkeypatch):
    from src.services.production_readiness import ProductionReadinessService

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": [{"id": "local-vlm"}]}

    class FakeClient:
        def __init__(self, timeout, trust_env):
            self.timeout = timeout
            self.trust_env = trust_env

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, url):
            if url == "http://127.0.0.1:8080/health":
                return Mock(json=lambda: {"status": "ok"})
            assert url == "http://127.0.0.1:8080/v1/models"
            return FakeResponse()

    monkeypatch.setattr("src.services.production_readiness.httpx.Client", FakeClient)
    monkeypatch.setattr("src.services.production_readiness.settings.LOCAL_REVIEW_BACKEND", "llama_cpp")
    monkeypatch.setattr("src.services.production_readiness.settings.LOCAL_REVIEW_BASE_URL", "http://127.0.0.1:8080")
    monkeypatch.setattr("src.services.production_readiness.settings.LOCAL_REVIEW_MODEL", "local-vlm")

    blockers = []
    report = ProductionReadinessService(Mock())._reviewer_check(blockers, probe_live=True)

    assert report["probe"]["status"] == "available"
    assert report["probe"]["model_available"] is True
    assert not any(item.code in {"reviewer_probe_failed", "reviewer_model_not_available"} for item in blockers)


def test_production_readiness_blocks_missing_llama_cpp_review_model(monkeypatch):
    from src.services.production_readiness import ProductionReadinessService

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": [{"id": "other-vlm"}]}

    class FakeClient:
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, _url):
            if _url == "http://127.0.0.1:8080/health":
                return Mock(json=lambda: {"status": "ok"})
            return FakeResponse()

    monkeypatch.setattr("src.services.production_readiness.httpx.Client", FakeClient)
    monkeypatch.setattr("src.services.production_readiness.settings.LOCAL_REVIEW_BACKEND", "llama_cpp")
    monkeypatch.setattr("src.services.production_readiness.settings.LOCAL_REVIEW_BASE_URL", "http://127.0.0.1:8080/v1")
    monkeypatch.setattr("src.services.production_readiness.settings.LOCAL_REVIEW_MODEL", "local-vlm")

    blockers = []
    report = ProductionReadinessService(Mock())._reviewer_check(blockers, probe_live=True)

    assert report["probe"]["status"] == "model_missing"
    assert report["probe"]["models"] == ["other-vlm"]
    assert any(item.code == "reviewer_model_not_available" for item in blockers)


def test_production_readiness_blocks_unreachable_llama_cpp_reviewer(monkeypatch):
    from src.services.production_readiness import ProductionReadinessService

    class FakeClient:
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, _url):
            raise RuntimeError("connection refused")

    monkeypatch.setattr("src.services.production_readiness.httpx.Client", FakeClient)
    monkeypatch.setattr("src.services.production_readiness.settings.LOCAL_REVIEW_BACKEND", "llama_cpp")
    monkeypatch.setattr("src.services.production_readiness.settings.LOCAL_REVIEW_BASE_URL", "http://127.0.0.1:8080/v1")
    monkeypatch.setattr("src.services.production_readiness.settings.LOCAL_REVIEW_MODEL", "local-vlm")

    blockers = []
    report = ProductionReadinessService(Mock())._reviewer_check(blockers, probe_live=True)

    assert report["probe"]["status"] == "unavailable"
    assert "connection refused" in report["probe"]["error"]
    assert any(item.code == "reviewer_probe_failed" for item in blockers)


def test_production_readiness_accepts_required_image_postprocess(setup, monkeypatch):
    client, _, _ = setup
    monkeypatch.setattr("src.services.production_readiness.settings.GENERATION_REQUIRE_IMAGE_POSTPROCESS", True)
    monkeypatch.setattr(
        "src.services.production_readiness.settings.GENERATION_IMAGE_POSTPROCESS_COMMAND",
        "python C:/models/facefix/refine.py --input {input} --output {output}",
    )

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["checks"]["image_postprocess"]["required"] is True
    assert payload["checks"]["image_postprocess"]["configured"] is True
    assert len(payload["checks"]["image_postprocess"]["command_sha256"]) == 64
    assert not any(item["code"] == "image_postprocess_not_required" for item in payload["blockers"])
    assert not any(item["code"] == "image_postprocess_not_configured" for item in payload["blockers"])


def test_production_readiness_reports_video_postprocess_contract(setup, monkeypatch):
    client, _, _ = setup
    monkeypatch.setattr("src.services.production_readiness.settings.GENERATION_VIDEO_POSTPROCESS", True)
    monkeypatch.setattr("src.services.production_readiness.settings.GENERATION_WIDTH", 768)
    monkeypatch.setattr("src.services.production_readiness.settings.GENERATION_HEIGHT", 1344)
    monkeypatch.setattr("src.services.production_readiness.settings.GENERATION_VIDEO_OUTPUT_FPS", 24)

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    postprocess = payload["checks"]["video_postprocess"]
    assert postprocess == {
        "enabled": True,
        "width": 768,
        "height": 1344,
        "fps": 24,
        "frame_contract": "scale_pad_setsar_fps_yuv420p",
        "codec": "libx264",
        "crf": 18,
        "preset": "slow",
        "movflags": "+faststart",
    }
    assert not any(item["code"] == "video_postprocess_disabled" for item in payload["blockers"])


def test_production_readiness_blocks_disabled_video_postprocess(setup, monkeypatch):
    client, _, _ = setup
    monkeypatch.setattr("src.services.production_readiness.settings.GENERATION_VIDEO_POSTPROCESS", False)

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["checks"]["video_postprocess"]["enabled"] is False
    assert any(item["code"] == "video_postprocess_disabled" for item in payload["blockers"])


def test_production_readiness_reports_weak_story_rhythm(setup):
    client, db, _ = setup
    project = db.query(Project).filter(Project.id == 1).one()
    db.query(Scene).filter(Scene.project_id == 1).delete()
    for index in range(1, 5):
        db.add(Scene(
            project_id=1,
            scene_number=index,
            visual_description=f"A calm room with people standing quietly scene {index}",
            dialogue="" if index % 2 else "They talk calmly.",
        ))
    project.script = json.dumps({"scenes": [{"scene_number": index, "characters": []} for index in range(1, 5)]})
    db.commit()

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    rhythm = payload["checks"]["story_rhythm"]
    assert rhythm["status"] in {"warn", "weak"}
    assert {"hook", "escalation", "reversal", "ending_hook"}.issubset(set(rhythm["missing"]))
    story_room = payload["checks"]["story_room"]
    assert story_room["status"] == "weak"
    assert "market_brief" in story_room["missing"]
    assert story_room["rewrite_actions"]
    assert any(item["code"] == "weak_story_rhythm" for item in payload["blockers"])
    assert any(item["code"] == "weak_story_room_quality" for item in payload["blockers"])


def test_story_room_approval_endpoint_fails_closed_for_weak_story(setup):
    client, _, _ = setup

    response = client.post(
        "/api/projects/1/approve-story-room",
        json={"notes": "not ready"},
    )

    assert response.status_code == 409
    assert "requires a passing report" in response.json()["detail"]


def test_production_readiness_requires_real_sample_validation_summary(setup):
    client, _, _ = setup

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["checks"]["sample_validation"]["status"] == "missing"
    assert any(item["code"] == "missing_sample_validation" for item in payload["warnings"])
    assert any(item["code"] == "sample_validation_not_production_ready" for item in payload["blockers"])


def test_production_readiness_accepts_passing_sample_validation_summary(setup):
    client, _, path = setup
    validation_dir = path / "storage" / "validation"
    validation_dir.mkdir(parents=True, exist_ok=True)
    (validation_dir / "validation_summary.json").write_text(json.dumps({
        "status": "ready_for_seed_dance_candidate",
        "quality_scorecard": {
            "status": "clean",
            "production_score": 4.7,
            "next_focus": None,
            "weakest_dimensions": [],
        },
        "checks": {
            "video_review_passed": True,
            "video_identity_gate_passed": True,
            "video_temporal_gate_passed": True,
            "video_aesthetic_gate_passed": True,
            "video_platform_reference_gate_passed": True,
            "video_character_distinctiveness_gate_passed": True,
            "video_performance_gate_passed": True,
            "baseline_contact_sheet_present": True,
            "baseline_comparison_passed": True,
            "manual_review_covers_rendered_cases": True,
            "manual_review_missing_case_ids": [],
            "manual_clip_review_present": True,
            "manual_clip_score": 4.3,
            "manual_clip_review_passed": True,
            "manual_case_dimension_review_passed": True,
            "manual_case_dimension_review": {"missing": [], "low": []},
            "manual_clip_dimension_review_passed": True,
            "manual_clip_dimension_review": {"missing": [], "low": []},
            "manual_blocking_issues": [],
            "manual_blocking_issues_passed": True,
            "repair_queue_empty": True,
            "manual_review_passed": True,
            "image_review_present": True,
            "image_review_covers_rendered_cases": True,
            "image_review_missing_case_ids": [],
            "image_review_passed": True,
            "image_platform_reference_gate_passed": True,
            "render_profile": {
                "quality_mode": "ultra",
                "optimization_mode": "quality",
                "prompt_optimization": True,
                "parameter_optimization": True,
            },
            "render_profile_passed": True,
            "render_workflow_parameters_passed": True,
            "sample_coverage_passed": True,
            "sample_coverage": {"missing": []},
            "quality_scorecard_production_score": 4.7,
            "quality_scorecard_next_focus": None,
        },
        "action_items": [],
    }), encoding="utf-8")

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    validation = payload["checks"]["sample_validation"]
    assert validation["status"] == "ready_for_seed_dance_candidate"
    assert validation["checks"]["video_identity_gate_passed"] is True
    assert validation["checks"]["video_aesthetic_gate_passed"] is True
    assert validation["checks"]["video_platform_reference_gate_passed"] is True
    assert validation["checks"]["video_character_distinctiveness_gate_passed"] is True
    assert validation["checks"]["video_performance_gate_passed"] is True
    assert validation["checks"]["baseline_contact_sheet_present"] is True
    assert validation["checks"]["render_profile_passed"] is True
    assert validation["checks"]["render_workflow_parameters_passed"] is True
    assert validation["checks"]["sample_coverage_passed"] is True
    assert validation["checks"]["image_review_passed"] is True
    assert validation["checks"]["image_platform_reference_gate_passed"] is True
    assert validation["checks"]["image_review_covers_rendered_cases"] is True
    assert validation["checks"]["image_review_missing_case_ids"] == []
    assert validation["checks"]["render_profile"]["quality_mode"] == "ultra"
    assert validation["checks"]["manual_review_covers_rendered_cases"] is True
    assert validation["checks"]["manual_review_missing_case_ids"] == []
    assert validation["checks"]["manual_clip_review_passed"] is True
    assert validation["checks"]["manual_case_dimension_review_passed"] is True
    assert validation["checks"]["manual_clip_dimension_review_passed"] is True
    assert validation["checks"]["manual_blocking_issues_passed"] is True
    assert validation["checks"]["repair_queue_empty"] is True
    assert validation["quality_scorecard"]["production_score"] == 4.7
    assert validation["checks"]["quality_scorecard_production_score"] == 4.7
    assert validation["checks"]["quality_scorecard_next_focus"] is None
    assert not any(item["code"] == "missing_sample_validation" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_not_ready" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_render_profile_not_production" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_workflow_parameters_missing" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_coverage_missing" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_image_review_not_passed" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_image_platform_reference_gate_not_passed" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_video_review_not_passed" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_video_identity_gate_not_passed" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_video_temporal_gate_not_passed" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_video_aesthetic_gate_not_passed" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_video_platform_reference_gate_not_passed" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_video_character_distinctiveness_gate_not_passed" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_video_performance_gate_not_passed" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_baseline_comparison_not_passed" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_manual_review_incomplete" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_baseline_contact_sheet_missing" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_manual_clip_review_not_passed" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_manual_case_dimensions_not_passed" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_manual_clip_dimensions_not_passed" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_manual_blocking_issues" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_manual_review_not_passed" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_repair_queue_not_empty" for item in payload["warnings"])
    assert not any(item["code"] == "sample_validation_quality_scorecard_needs_repair" for item in payload["warnings"])


def test_production_readiness_rejects_sample_validation_bound_to_a_changed_local_video_workflow(setup, monkeypatch):
    client, _, path = setup
    from src.config import settings
    from src.services.video_engine_preflight import local_video_model_fingerprint

    workflow = path / "wan_video.json"
    workflow.write_text(json.dumps({"1": {"class_type": "Wan2.2ImageToVideo"}}), encoding="utf-8")
    monkeypatch.setattr(settings, "COMFYUI_VIDEO_WORKFLOW_PATH", str(workflow))
    monkeypatch.setattr(settings, "LOCAL_VIDEO_MODEL_PROFILE", "auto")
    monkeypatch.setattr(settings, "GENERATION_VIDEO_MODEL_FPS", 24)
    monkeypatch.setattr(settings, "GENERATION_VIDEO_MAX_FRAMES", 96)
    stale_binding = local_video_model_fingerprint(str(workflow))
    monkeypatch.setattr(settings, "GENERATION_VIDEO_MAX_FRAMES", 120)
    validation_dir = path / "storage" / "validation"
    validation_dir.mkdir(parents=True, exist_ok=True)
    (validation_dir / "validation_summary.json").write_text(json.dumps({
        "status": "ready_for_seed_dance_candidate",
        "local_video_model": stale_binding,
        "checks": {},
    }), encoding="utf-8")

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    validation = response.json()["checks"]["sample_validation"]
    assert validation["local_video_model"]["binding_matches"] is False
    assert any(item["code"] == "sample_validation_model_binding_stale" for item in response.json()["warnings"])


def test_production_readiness_warns_when_sample_coverage_is_incomplete(setup):
    client, _, path = setup
    validation_dir = path / "storage" / "validation"
    validation_dir.mkdir(parents=True, exist_ok=True)
    (validation_dir / "validation_summary.json").write_text(json.dumps({
        "status": "ready_for_seed_dance_candidate",
        "checks": {
            "video_review_passed": True,
            "video_identity_gate_passed": True,
            "video_temporal_gate_passed": True,
            "video_aesthetic_gate_passed": True,
            "video_character_distinctiveness_gate_passed": True,
            "video_performance_gate_passed": True,
            "baseline_contact_sheet_present": True,
            "baseline_comparison_passed": True,
            "manual_review_covers_rendered_cases": True,
            "manual_review_missing_case_ids": [],
            "manual_clip_review_present": True,
            "manual_clip_score": 4.3,
            "manual_clip_review_passed": True,
            "manual_case_dimension_review_passed": True,
            "manual_case_dimension_review": {"missing": [], "low": []},
            "manual_clip_dimension_review_passed": True,
            "manual_clip_dimension_review": {"missing": [], "low": []},
            "manual_blocking_issues": [],
            "manual_blocking_issues_passed": True,
            "repair_queue_empty": True,
            "manual_review_passed": True,
            "image_review_present": True,
            "image_review_covers_rendered_cases": True,
            "image_review_missing_case_ids": [],
            "image_review_passed": True,
            "render_profile": {
                "quality_mode": "ultra",
                "optimization_mode": "quality",
                "prompt_optimization": True,
                "parameter_optimization": True,
            },
            "render_profile_passed": True,
            "render_workflow_parameters_passed": True,
            "sample_coverage_passed": False,
            "sample_coverage": {"missing": ["distinct_role_reverse_shot", "stylized_generated_source"]},
        },
        "action_items": [],
    }), encoding="utf-8")

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    validation = payload["checks"]["sample_validation"]
    assert validation["checks"]["sample_coverage_passed"] is False
    issue = next(item for item in payload["warnings"] if item["code"] == "sample_validation_coverage_missing")
    assert "distinct_role_reverse_shot" in issue["message"]


def test_production_readiness_warns_when_manual_dimensions_fail(setup):
    client, _, path = setup
    validation_dir = path / "storage" / "validation"
    validation_dir.mkdir(parents=True, exist_ok=True)
    (validation_dir / "validation_summary.json").write_text(json.dumps({
        "status": "ready_for_seed_dance_candidate",
        "checks": {
            "video_review_passed": True,
            "video_identity_gate_passed": True,
            "video_temporal_gate_passed": True,
            "video_aesthetic_gate_passed": True,
            "video_character_distinctiveness_gate_passed": True,
            "video_performance_gate_passed": True,
            "baseline_contact_sheet_present": True,
            "baseline_comparison_passed": True,
            "manual_review_covers_rendered_cases": True,
            "manual_review_missing_case_ids": [],
            "manual_clip_review_present": True,
            "manual_clip_score": 4.3,
            "manual_clip_review_passed": False,
            "manual_case_dimension_review_passed": False,
            "manual_case_dimension_review": {
                "missing": [{"id": "reaction", "dimension": "platform_aesthetic"}],
                "low": [],
            },
            "manual_clip_dimension_review_passed": False,
            "manual_clip_dimension_review": {
                "missing": [],
                "low": [{"id": "1", "dimension": "acting_performance", "score": 3.5}],
            },
            "manual_blocking_issues": [],
            "manual_blocking_issues_passed": True,
            "repair_queue_empty": True,
            "manual_review_passed": False,
            "image_review_present": True,
            "image_review_covers_rendered_cases": True,
            "image_review_missing_case_ids": [],
            "image_review_passed": True,
            "render_profile": {
                "quality_mode": "ultra",
                "optimization_mode": "quality",
                "prompt_optimization": True,
                "parameter_optimization": True,
            },
            "render_profile_passed": True,
            "render_workflow_parameters_passed": True,
            "sample_coverage_passed": True,
            "sample_coverage": {"missing": []},
        },
        "action_items": [],
    }), encoding="utf-8")

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    validation = payload["checks"]["sample_validation"]
    assert validation["checks"]["manual_case_dimension_review_passed"] is False
    assert validation["checks"]["manual_clip_dimension_review_passed"] is False
    codes = {item["code"] for item in payload["warnings"]}
    assert "sample_validation_manual_case_dimensions_not_passed" in codes
    assert "sample_validation_manual_clip_dimensions_not_passed" in codes


def test_production_readiness_warns_when_sample_image_review_is_missing(setup):
    client, _, path = setup
    validation_dir = path / "storage" / "validation"
    validation_dir.mkdir(parents=True, exist_ok=True)
    (validation_dir / "validation_summary.json").write_text(json.dumps({
        "status": "ready_for_seed_dance_candidate",
        "checks": {
            "video_review_passed": True,
            "video_identity_gate_passed": True,
            "video_temporal_gate_passed": True,
            "video_aesthetic_gate_passed": True,
            "video_character_distinctiveness_gate_passed": True,
            "video_performance_gate_passed": True,
            "baseline_comparison_passed": True,
            "manual_review_covers_rendered_cases": True,
            "manual_review_missing_case_ids": [],
            "manual_review_passed": True,
            "render_profile": {
                "quality_mode": "ultra",
                "optimization_mode": "quality",
                "prompt_optimization": True,
                "parameter_optimization": True,
            },
            "render_profile_passed": True,
            "render_workflow_parameters_passed": True,
            "image_review_present": False,
            "image_review_covers_rendered_cases": False,
            "image_review_missing_case_ids": ["reaction"],
            "image_review_passed": False,
        },
        "action_items": ["Run review-images."],
    }), encoding="utf-8")

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    validation = payload["checks"]["sample_validation"]
    assert validation["checks"]["image_review_passed"] is False
    assert validation["checks"]["image_review_missing_case_ids"] == ["reaction"]
    assert any(item["code"] == "sample_validation_image_review_not_passed" for item in payload["warnings"])
    assert any("reaction" in item["message"] for item in payload["warnings"])


def test_production_readiness_warns_when_sample_image_platform_reference_gate_fails(setup):
    client, _, path = setup
    validation_dir = path / "storage" / "validation"
    validation_dir.mkdir(parents=True, exist_ok=True)
    (validation_dir / "validation_summary.json").write_text(json.dumps({
        "status": "partial_needs_review",
        "checks": {
            "video_review_passed": True,
            "video_identity_gate_passed": True,
            "video_temporal_gate_passed": True,
            "video_aesthetic_gate_passed": True,
            "video_platform_reference_gate_passed": True,
            "video_character_distinctiveness_gate_passed": True,
            "video_performance_gate_passed": True,
            "baseline_contact_sheet_present": True,
            "baseline_comparison_passed": True,
            "manual_review_covers_rendered_cases": True,
            "manual_review_missing_case_ids": [],
            "manual_clip_review_present": True,
            "manual_clip_score": 4.3,
            "manual_clip_review_passed": True,
            "manual_blocking_issues": [],
            "manual_blocking_issues_passed": True,
            "repair_queue_empty": True,
            "manual_review_passed": True,
            "image_review_present": True,
            "image_review_covers_rendered_cases": True,
            "image_review_missing_case_ids": [],
            "image_review_passed": True,
            "image_platform_reference_gate_passed": False,
            "render_profile": {
                "quality_mode": "ultra",
                "optimization_mode": "quality",
                "prompt_optimization": True,
                "parameter_optimization": True,
            },
            "render_profile_passed": True,
            "render_workflow_parameters_passed": True,
            "sample_coverage_passed": True,
            "sample_coverage": {"missing": []},
        },
        "action_items": ["Improve rendered keyframes until image platform-reference review passes."],
    }), encoding="utf-8")

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    validation = payload["checks"]["sample_validation"]
    assert validation["checks"]["image_platform_reference_gate_passed"] is False
    assert any(item["code"] == "sample_validation_image_platform_reference_gate_not_passed" for item in payload["warnings"])


def test_production_readiness_warns_when_sample_quality_scorecard_needs_repair(setup):
    client, _, path = setup
    validation_dir = path / "storage" / "validation"
    validation_dir.mkdir(parents=True, exist_ok=True)
    (validation_dir / "validation_summary.json").write_text(json.dumps({
        "status": "partial_needs_review",
        "quality_scorecard": {
            "status": "needs_repair",
            "production_score": 2.8,
            "next_focus": {
                "dimension": "platform_aesthetic",
                "suggested_action": "refine_prompt_composition",
            },
            "weakest_dimensions": [{
                "dimension": "platform_aesthetic",
                "score": 2.5,
                "issue_count": 2,
                "scenes": [3],
            }],
        },
        "checks": {
            "video_review_passed": True,
            "video_identity_gate_passed": True,
            "video_temporal_gate_passed": True,
            "video_aesthetic_gate_passed": True,
            "video_platform_reference_gate_passed": True,
            "video_character_distinctiveness_gate_passed": True,
            "video_performance_gate_passed": True,
            "baseline_contact_sheet_present": True,
            "baseline_comparison_passed": True,
            "manual_review_covers_rendered_cases": True,
            "manual_review_missing_case_ids": [],
            "manual_clip_review_present": True,
            "manual_clip_score": 4.3,
            "manual_clip_review_passed": True,
            "manual_case_dimension_review_passed": True,
            "manual_clip_dimension_review_passed": True,
            "manual_blocking_issues": [],
            "manual_blocking_issues_passed": True,
            "repair_queue_empty": True,
            "manual_review_passed": True,
            "image_review_present": True,
            "image_review_covers_rendered_cases": True,
            "image_review_missing_case_ids": [],
            "image_review_passed": True,
            "image_platform_reference_gate_passed": True,
            "render_profile": {
                "quality_mode": "ultra",
                "optimization_mode": "quality",
                "prompt_optimization": True,
                "parameter_optimization": True,
            },
            "render_profile_passed": True,
            "render_workflow_parameters_passed": True,
            "sample_coverage_passed": True,
            "sample_coverage": {"missing": []},
        },
        "action_items": ["Resolve platform aesthetic gap."],
    }), encoding="utf-8")

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    validation = payload["checks"]["sample_validation"]
    assert validation["quality_scorecard"]["status"] == "needs_repair"
    assert validation["checks"]["quality_scorecard_production_score"] == 2.8
    assert validation["checks"]["quality_scorecard_next_focus"]["dimension"] == "platform_aesthetic"
    issue = next(item for item in payload["warnings"] if item["code"] == "sample_validation_quality_scorecard_needs_repair")
    assert "platform_aesthetic" in issue["message"]
    assert "refine_prompt_composition" in issue["message"]


def test_production_readiness_warns_when_clean_sample_scorecard_score_is_low(setup):
    client, _, path = setup
    validation_dir = path / "storage" / "validation"
    validation_dir.mkdir(parents=True, exist_ok=True)
    (validation_dir / "validation_summary.json").write_text(json.dumps({
        "status": "ready_for_seed_dance_candidate",
        "quality_scorecard": {
            "status": "clean",
            "production_score": 3.9,
            "next_focus": None,
            "weakest_dimensions": [],
        },
        "checks": {
            "video_review_passed": True,
            "video_identity_gate_passed": True,
            "video_temporal_gate_passed": True,
            "video_aesthetic_gate_passed": True,
            "video_platform_reference_gate_passed": True,
            "video_character_distinctiveness_gate_passed": True,
            "video_performance_gate_passed": True,
            "baseline_contact_sheet_present": True,
            "baseline_comparison_passed": True,
            "manual_review_covers_rendered_cases": True,
            "manual_review_missing_case_ids": [],
            "manual_clip_review_present": True,
            "manual_clip_score": 4.3,
            "manual_clip_review_passed": True,
            "manual_case_dimension_review_passed": True,
            "manual_case_dimension_review": {"missing": [], "low": []},
            "manual_clip_dimension_review_passed": True,
            "manual_clip_dimension_review": {"missing": [], "low": []},
            "manual_blocking_issues": [],
            "manual_blocking_issues_passed": True,
            "repair_queue_empty": True,
            "manual_review_passed": True,
            "image_review_present": True,
            "image_review_covers_rendered_cases": True,
            "image_review_missing_case_ids": [],
            "image_review_passed": True,
            "image_platform_reference_gate_passed": True,
            "render_profile": {
                "quality_mode": "ultra",
                "optimization_mode": "quality",
                "prompt_optimization": True,
                "parameter_optimization": True,
            },
            "render_profile_passed": True,
            "render_workflow_parameters_passed": True,
            "sample_coverage_passed": True,
            "sample_coverage": {"missing": []},
            "quality_scorecard_production_score": 3.9,
            "quality_scorecard_next_focus": None,
        },
        "action_items": [],
    }), encoding="utf-8")

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    validation = payload["checks"]["sample_validation"]
    assert validation["quality_scorecard"]["status"] == "clean"
    assert validation["checks"]["quality_scorecard_production_score"] == 3.9
    issue = next(
        item
        for item in payload["warnings"]
        if item["code"] == "sample_validation_quality_scorecard_production_score_low"
    )
    assert "4.2" in issue["message"]
    assert "3.9" in issue["message"]


def test_production_readiness_warns_when_sample_video_gates_fail(setup):
    client, _, path = setup
    validation_dir = path / "storage" / "validation"
    validation_dir.mkdir(parents=True, exist_ok=True)
    (validation_dir / "validation_summary.json").write_text(json.dumps({
        "status": "partial_needs_review",
        "checks": {
            "video_review_passed": False,
            "video_identity_gate_passed": False,
            "video_temporal_gate_passed": False,
            "video_aesthetic_gate_passed": False,
            "video_platform_reference_gate_passed": False,
            "video_character_distinctiveness_gate_passed": False,
            "video_performance_gate_passed": False,
            "baseline_contact_sheet_present": True,
            "baseline_comparison_passed": True,
            "manual_review_covers_rendered_cases": True,
            "manual_review_missing_case_ids": [],
            "manual_clip_review_present": True,
            "manual_clip_score": 4.3,
            "manual_clip_review_passed": True,
            "manual_blocking_issues": [],
            "manual_blocking_issues_passed": True,
            "repair_queue_empty": True,
            "manual_review_passed": True,
            "image_review_present": True,
            "image_review_covers_rendered_cases": True,
            "image_review_missing_case_ids": [],
            "image_review_passed": True,
            "render_profile": {
                "quality_mode": "ultra",
                "optimization_mode": "quality",
                "prompt_optimization": True,
                "parameter_optimization": True,
            },
            "render_profile_passed": True,
            "render_workflow_parameters_passed": True,
        },
        "action_items": ["Run review-video."],
    }), encoding="utf-8")

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    codes = {item["code"] for item in payload["warnings"]}
    assert "sample_validation_video_review_not_passed" in codes
    assert "sample_validation_video_identity_gate_not_passed" in codes
    assert "sample_validation_video_temporal_gate_not_passed" in codes
    assert "sample_validation_video_aesthetic_gate_not_passed" in codes
    assert "sample_validation_video_platform_reference_gate_not_passed" in codes
    assert "sample_validation_video_character_distinctiveness_gate_not_passed" in codes
    assert "sample_validation_video_performance_gate_not_passed" in codes


def test_production_readiness_warns_when_sample_baseline_contact_sheet_is_missing(setup):
    client, _, path = setup
    validation_dir = path / "storage" / "validation"
    validation_dir.mkdir(parents=True, exist_ok=True)
    (validation_dir / "validation_summary.json").write_text(json.dumps({
        "status": "ready_for_seed_dance_candidate",
        "checks": {
            "video_review_passed": True,
            "video_identity_gate_passed": True,
            "video_temporal_gate_passed": True,
            "video_aesthetic_gate_passed": True,
            "video_performance_gate_passed": True,
            "baseline_contact_sheet_present": False,
            "baseline_comparison_passed": False,
            "manual_review_covers_rendered_cases": True,
            "manual_review_missing_case_ids": [],
            "manual_review_passed": True,
            "image_review_present": True,
            "image_review_covers_rendered_cases": True,
            "image_review_missing_case_ids": [],
            "image_review_passed": True,
            "render_profile": {
                "quality_mode": "ultra",
                "optimization_mode": "quality",
                "prompt_optimization": True,
                "parameter_optimization": True,
            },
            "render_profile_passed": True,
            "render_workflow_parameters_passed": True,
        },
        "action_items": ["Rerun compare-baseline."],
    }), encoding="utf-8")

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    validation = payload["checks"]["sample_validation"]
    assert validation["checks"]["baseline_contact_sheet_present"] is False
    assert any(item["code"] == "sample_validation_baseline_contact_sheet_missing" for item in payload["warnings"])


def test_production_readiness_warns_when_sample_manual_clip_review_is_missing(setup):
    client, _, path = setup
    validation_dir = path / "storage" / "validation"
    validation_dir.mkdir(parents=True, exist_ok=True)
    (validation_dir / "validation_summary.json").write_text(json.dumps({
        "status": "ready_for_seed_dance_candidate",
        "checks": {
            "video_review_passed": True,
            "video_identity_gate_passed": True,
            "video_temporal_gate_passed": True,
            "video_aesthetic_gate_passed": True,
            "video_performance_gate_passed": True,
            "baseline_contact_sheet_present": True,
            "baseline_comparison_passed": True,
            "manual_review_covers_rendered_cases": True,
            "manual_review_missing_case_ids": [],
            "manual_clip_review_present": False,
            "manual_clip_score": None,
            "manual_clip_review_passed": False,
            "manual_review_passed": False,
            "image_review_present": True,
            "image_review_covers_rendered_cases": True,
            "image_review_missing_case_ids": [],
            "image_review_passed": True,
            "render_profile": {
                "quality_mode": "ultra",
                "optimization_mode": "quality",
                "prompt_optimization": True,
                "parameter_optimization": True,
            },
            "render_profile_passed": True,
            "render_workflow_parameters_passed": True,
        },
        "action_items": ["Add manual clip review."],
    }), encoding="utf-8")

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    validation = payload["checks"]["sample_validation"]
    assert validation["checks"]["manual_clip_review_passed"] is False
    assert any(item["code"] == "sample_validation_manual_clip_review_not_passed" for item in payload["warnings"])


def test_production_readiness_warns_when_sample_repair_queue_is_not_empty(setup):
    client, _, path = setup
    validation_dir = path / "storage" / "validation"
    validation_dir.mkdir(parents=True, exist_ok=True)
    (validation_dir / "validation_summary.json").write_text(json.dumps({
        "status": "ready_for_seed_dance_candidate",
        "checks": {
            "video_review_passed": True,
            "video_identity_gate_passed": True,
            "video_temporal_gate_passed": True,
            "video_aesthetic_gate_passed": True,
            "video_performance_gate_passed": True,
            "baseline_contact_sheet_present": True,
            "baseline_comparison_passed": True,
            "manual_review_covers_rendered_cases": True,
            "manual_review_missing_case_ids": [],
            "manual_clip_review_present": True,
            "manual_clip_score": 4.3,
            "manual_clip_review_passed": True,
            "repair_queue_empty": False,
            "manual_review_passed": True,
            "image_review_present": True,
            "image_review_covers_rendered_cases": True,
            "image_review_missing_case_ids": [],
            "image_review_passed": True,
            "render_profile": {
                "quality_mode": "ultra",
                "optimization_mode": "quality",
                "prompt_optimization": True,
                "parameter_optimization": True,
            },
            "render_profile_passed": True,
            "render_workflow_parameters_passed": True,
        },
        "repair_queue": [{"action": "regenerate_character_identity"}],
        "action_items": ["Resolve all repair_queue actions."],
    }), encoding="utf-8")

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    validation = payload["checks"]["sample_validation"]
    assert validation["checks"]["repair_queue_empty"] is False
    assert any(item["code"] == "sample_validation_repair_queue_not_empty" for item in payload["warnings"])


def test_production_readiness_warns_when_sample_manual_blocking_issues_exist(setup):
    client, _, path = setup
    validation_dir = path / "storage" / "validation"
    validation_dir.mkdir(parents=True, exist_ok=True)
    (validation_dir / "validation_summary.json").write_text(json.dumps({
        "status": "ready_for_seed_dance_candidate",
        "checks": {
            "video_review_passed": True,
            "video_identity_gate_passed": True,
            "video_temporal_gate_passed": True,
            "video_aesthetic_gate_passed": True,
            "video_performance_gate_passed": True,
            "baseline_contact_sheet_present": True,
            "baseline_comparison_passed": True,
            "manual_review_covers_rendered_cases": True,
            "manual_review_missing_case_ids": [],
            "manual_clip_review_present": True,
            "manual_clip_score": 4.3,
            "manual_clip_review_passed": True,
            "manual_blocking_issues": [{"id": "discovery", "blocking_issues": ["identity drift"]}],
            "manual_blocking_issues_passed": False,
            "repair_queue_empty": True,
            "manual_review_passed": False,
            "image_review_present": True,
            "image_review_covers_rendered_cases": True,
            "image_review_missing_case_ids": [],
            "image_review_passed": True,
            "render_profile": {
                "quality_mode": "ultra",
                "optimization_mode": "quality",
                "prompt_optimization": True,
                "parameter_optimization": True,
            },
            "render_profile_passed": True,
            "render_workflow_parameters_passed": True,
        },
        "action_items": ["Resolve manual blocking issues."],
    }), encoding="utf-8")

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    validation = payload["checks"]["sample_validation"]
    assert validation["checks"]["manual_blocking_issues_passed"] is False
    assert any(item["code"] == "sample_validation_manual_blocking_issues" for item in payload["warnings"])


def test_production_readiness_warns_when_sample_render_profile_is_not_production(setup):
    client, _, path = setup
    validation_dir = path / "storage" / "validation"
    validation_dir.mkdir(parents=True, exist_ok=True)
    (validation_dir / "validation_summary.json").write_text(json.dumps({
        "status": "ready_for_seed_dance_candidate",
        "checks": {
            "video_review_passed": True,
            "video_identity_gate_passed": True,
            "video_temporal_gate_passed": True,
            "video_aesthetic_gate_passed": True,
            "video_performance_gate_passed": True,
            "baseline_comparison_passed": True,
            "manual_review_covers_rendered_cases": True,
            "manual_review_missing_case_ids": [],
            "manual_review_passed": True,
            "render_profile": {"quality_mode": "normal", "optimization_mode": "balanced"},
            "render_profile_passed": False,
            "render_workflow_parameters_passed": False,
        },
        "action_items": [],
    }), encoding="utf-8")

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    validation = payload["checks"]["sample_validation"]
    assert validation["checks"]["render_profile_passed"] is False
    assert any(item["code"] == "sample_validation_render_profile_not_production" for item in payload["warnings"])


def test_production_readiness_warns_when_sample_workflow_parameters_are_missing(setup):
    client, _, path = setup
    validation_dir = path / "storage" / "validation"
    validation_dir.mkdir(parents=True, exist_ok=True)
    (validation_dir / "validation_summary.json").write_text(json.dumps({
        "status": "ready_for_seed_dance_candidate",
        "checks": {
            "video_review_passed": True,
            "video_identity_gate_passed": True,
            "video_temporal_gate_passed": True,
            "video_aesthetic_gate_passed": True,
            "video_performance_gate_passed": True,
            "baseline_comparison_passed": True,
            "manual_review_covers_rendered_cases": True,
            "manual_review_missing_case_ids": [],
            "manual_review_passed": True,
            "render_profile": {
                "quality_mode": "ultra",
                "optimization_mode": "quality",
                "prompt_optimization": True,
                "parameter_optimization": True,
            },
            "render_profile_passed": True,
            "render_workflow_parameters_passed": False,
        },
        "action_items": [],
    }), encoding="utf-8")

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    validation = payload["checks"]["sample_validation"]
    assert validation["checks"]["render_workflow_parameters_passed"] is False
    assert any(item["code"] == "sample_validation_workflow_parameters_missing" for item in payload["warnings"])


def test_production_readiness_reports_missing_character_references(setup):
    client, db, _ = setup
    project = db.query(Project).filter(Project.id == 1).one()
    scene = db.query(Scene).filter(Scene.project_id == 1).one()
    scene.character_name = "Alice"
    scene.visual_description = "Alice stands by the table and opens the sealed letter."
    project.script = json.dumps({"scenes": [{"scene_number": 1, "characters": ["Alice"]}]})
    db.add(Character(project_id=1, name="Alice", appearance="woman, black hair, red coat"))
    db.commit()

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert any(item["code"] == "missing_character_references" for item in payload["blockers"])
    assert payload["checks"]["characters"]["visible_character_names"] == ["Alice"]
    assert payload["checks"]["characters"]["missing_references"] == ["Alice"]


def test_production_readiness_returns_atomic_split_hints_for_overloaded_shots(setup):
    client, db, _ = setup
    project = db.query(Project).filter(Project.id == 1).one()
    scene = db.query(Scene).filter(Scene.project_id == 1).one()
    scene.visual_description = (
        "Alice enters the room and then sits down while Bob and Cara fight as the camera pans around them"
    )
    scene.dialogue = "Stop, both of you."
    project.script = json.dumps({"scenes": [{"scene_number": 1, "characters": ["Alice", "Bob", "Cara"]}]})
    db.commit()

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert any(item["code"] == "overloaded_shots" for item in payload["blockers"])
    shot = payload["checks"]["shot_complexity"]["scenes"][0]
    assert shot["status"] == "needs_split"
    assert len(shot["suggested_atomic_shots"]) >= 2
    atomic_shots = shot["suggested_atomic_shots"]
    assert atomic_shots[0]["shot_role"] == "establishing"
    assert atomic_shots[0]["visible_characters"] == ["Alice", "Bob"]
    assert atomic_shots[1]["shot_role"] == "dialogue_reaction"
    assert atomic_shots[1]["visible_characters"] == ["Alice"]
    assert {item["visible_characters"][0] for item in atomic_shots[2:]} == {"Bob", "Cara"}
    assert "static" in shot["suggested_atomic_shots"][0]["camera"]


def test_scene_decomposition_previews_then_atomically_applies_coverage(setup):
    client, db, _ = setup
    project = db.query(Project).filter(Project.id == 1).one()
    scene = db.query(Scene).filter(Scene.project_id == 1, Scene.scene_number == 1).one()
    scene.visual_description = "Alice confronts Bob across a desk in the same office"
    scene.dialogue = "Alice: You knew the truth all along."
    later = Scene(
        project_id=1,
        scene_number=2,
        visual_description="Bob leaves the office",
        image_prompt="stale prompt",
        image_path="stale.png",
        video_path="stale.mp4",
        audio_path="stale.wav",
        subtitle_path="stale.srt",
    )
    db.add(later)
    project.final_video_path = "stale_final.mp4"
    project.script = json.dumps({"scenes": [
        {
            "scene_number": 1,
            "location": "office",
            "description": scene.visual_description,
            "dialogue": scene.dialogue,
            "characters": ["Alice", "Bob"],
        },
        {
            "scene_number": 2,
            "location": "corridor",
            "description": later.visual_description,
            "characters": ["Bob"],
        },
    ]})
    db.commit()

    preview = client.post(
        "/api/projects/1/scenes/1/decompose",
        json={"dry_run": True},
    )

    assert preview.status_code == 200, preview.text
    assert preview.json()["applied"] is False
    assert preview.json()["scene_count_delta"] == 2
    assert db.query(Scene).filter(Scene.project_id == 1).count() == 2

    applied = client.post(
        "/api/projects/1/scenes/1/decompose",
        json={"dry_run": False},
    )

    assert applied.status_code == 200, applied.text
    assert applied.json()["applied"] is True
    scenes = db.query(Scene).filter(Scene.project_id == 1).order_by(Scene.scene_number).all()
    assert [item.scene_number for item in scenes] == [1, 2, 3, 4]
    assert [item.character_name for item in scenes[:3]] == [None, "Alice", None]
    assert scenes[1].dialogue == "You knew the truth all along."
    assert scenes[2].dialogue is None
    assert scenes[3].visual_description == "Bob leaves the office"
    assert scenes[3].image_prompt is None
    assert scenes[3].image_path is None
    assert scenes[3].video_path is None
    assert scenes[3].audio_path is None
    assert scenes[3].subtitle_path is None
    db.refresh(project)
    assert project.final_video_path is None
    script = json.loads(project.script)
    assert [item["scene_number"] for item in script["scenes"]] == [1, 2, 3, 4]
    assert script["scenes"][0]["location"] == "office"
    assert script["scenes"][1]["dialogue"] == "You knew the truth all along."
    assert script["scenes"][1]["decomposition"]["screen_positions"] == {"Alice": "frame left"}
    assert script["scenes"][1]["decomposition"]["eyeline_directions"] == {"Alice": "screen right"}
    assert script["scenes"][1]["shot_spec"]["shot_role"] == "dialogue_reaction"
    assert script["scenes"][1]["shot_spec"]["required_engine_capabilities"] == [
        "identity_reference", "performance_control",
    ]
    assert any(
        "Alice keeps eyeline toward screen right" in item
        for item in script["scenes"][1]["shot_spec"]["continuity_constraints"]
    )
    assert script["scenes"][3]["location"] == "corridor"


def test_compile_shot_contracts_upgrades_legacy_project_and_invalidates_old_video(setup):
    client, db, _ = setup
    project = db.query(Project).filter(Project.id == 1).one()
    scene = db.query(Scene).filter(Scene.project_id == 1, Scene.scene_number == 1).one()
    scene.visual_description = "Alice runs toward the locked door"
    scene.image_path = "approved.png"
    scene.audio_path = "approved.wav"
    scene.video_path = "old-generic.mp4"
    project.final_video_path = "old-final.mp4"
    project.script = json.dumps({"scenes": [{
        "scene_number": 1,
        "description": scene.visual_description,
        "characters": ["Alice"],
        "shot_spec": {},
    }]})
    db.commit()

    response = client.post("/api/projects/1/compile-shot-contracts")

    assert response.status_code == 200, response.text
    assert response.json()["changed_scene_numbers"] == [1]
    db.refresh(project)
    db.refresh(scene)
    assert project.final_video_path is None
    assert scene.video_path is None
    assert scene.image_path == "approved.png"
    assert scene.audio_path == "approved.wav"
    specification = json.loads(project.script)["scenes"][0]["shot_spec"]
    assert specification["shot_role"] == "action"
    assert specification["required_engine_capabilities"] == [
        "identity_reference", "motion_control",
    ]


def test_production_readiness_requires_character_identity_bible(setup):
    client, db, _ = setup
    project = db.query(Project).filter(Project.id == 1).one()
    scene = db.query(Scene).filter(Scene.project_id == 1).one()
    scene.character_name = "Alice"
    scene.visual_description = "Alice stands by the table and opens the sealed letter."
    project.script = json.dumps({"scenes": [{"scene_number": 1, "characters": ["Alice"]}]})
    db.add(Character(project_id=1, name="Alice", appearance="woman, black hair, red coat"))
    db.commit()

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert any(item["code"] == "missing_character_identity_bible" for item in payload["blockers"])
    assert payload["checks"]["characters"]["missing_identity_specs"] == ["Alice"]


def test_production_readiness_accepts_complete_identity_bible_but_requires_reference(setup):
    client, db, _ = setup
    from src.services.character_identity_service import CharacterIdentityService

    project = db.query(Project).filter(Project.id == 1).one()
    scene = db.query(Scene).filter(Scene.project_id == 1).one()
    scene.character_name = "Alice"
    scene.visual_description = "Alice stands by the table and opens the sealed letter."
    project.script = json.dumps({"scenes": [{"scene_number": 1, "characters": ["Alice"]}]})
    spec = CharacterIdentityService().build_identity_spec("Alice", "lead", project_id=1)
    db.add(Character(
        project_id=1,
        name="Alice",
        appearance=spec["identity_anchor"],
        visual_description=json.dumps(spec),
    ))
    db.commit()

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert not payload["checks"]["characters"]["missing_identity_specs"]
    assert payload["checks"]["characters"]["characters"][0]["has_identity_spec"] is True
    assert any(item["code"] == "missing_character_references" for item in payload["blockers"])


def test_character_asset_pack_freeze_clears_readiness_asset_pack_blocker(setup, monkeypatch):
    client, db, path = setup
    from src.services.character_identity_service import CharacterIdentityService

    project = db.query(Project).filter(Project.id == 1).one()
    scene = db.query(Scene).filter(Scene.project_id == 1).one()
    scene.character_name = "Alice"
    scene.visual_description = "Alice stands by the table and opens the sealed letter."
    project.script = json.dumps({"scenes": [{"scene_number": 1, "characters": ["Alice"]}]})
    spec = CharacterIdentityService().build_identity_spec("Alice", "lead", project_id=1)
    character = Character(
        project_id=1,
        name="Alice",
        appearance=spec["identity_anchor"],
        visual_description=json.dumps(spec),
    )
    db.add(character)
    db.commit()
    db.refresh(character)

    image = io.BytesIO()
    Image.new("RGB", (64, 64), "purple").save(image, format="PNG")
    upload = client.post(
        f"/api/projects/1/characters/{character.id}/reference",
        files={"file": ("alice.png", image.getvalue(), "image/png")},
    )
    assert upload.status_code == 200, upload.text

    before = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False}).json()
    assert "Alice" in before["checks"]["characters"]["missing_asset_packs"]
    assert any(item["code"] == "missing_character_asset_pack" for item in before["blockers"])

    frozen = client.post(
        f"/api/projects/1/characters/{character.id}/freeze-asset-pack",
        json={"notes": "approved", "voice_id": "voice-alice", "voice_style": "冷静克制", "voice_language": "zh-CN"},
    )
    assert frozen.status_code == 200, frozen.text
    assert frozen.json()["status"] == "frozen"
    restored = client.get(f"/api/projects/1/characters/{character.id}/asset-pack")
    assert restored.status_code == 200, restored.text
    assert restored.json()["asset_pack"]["voice_profile"] == {
        "voice_id": "voice-alice",
        "style": "冷静克制",
        "language": "zh-CN",
    }
    with monkeypatch.context() as voice:
        voice.setenv("TTS_PROTOCOL", "mimo_v25")
        readiness = client.get("/api/projects/1/production-readiness?include_engine_preflight=false").json()
        assert any(item["code"] == "invalid_character_voice_profile" for item in readiness["blockers"])
        assert readiness["checks"]["characters"]["characters"][0]["voice_binding"] == "invalid"
    freeze_url = f"/api/projects/1/characters/{character.id}/freeze-asset-pack"
    refrozen = client.post(freeze_url, json={"notes": "references updated"})
    assert refrozen.json()["asset_pack"]["voice_profile"] == restored.json()["asset_pack"]["voice_profile"]
    partial = client.post(freeze_url, json={"voice_style": "温柔"})
    assert partial.json()["asset_pack"]["voice_profile"] == {
        "voice_id": "voice-alice", "style": "温柔", "language": "zh-CN",
    }
    cleared = client.post(freeze_url, json={"voice_style": ""})
    assert cleared.json()["asset_pack"]["voice_profile"] == {"voice_id": "voice-alice", "language": "zh-CN"}
    updated = client.patch(
        f"/api/projects/1/characters/{character.id}",
        json={"personality": "外冷内热、克制但坚定"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["personality"] == "外冷内热、克制但坚定"
    stale_readiness = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False}).json()
    assert any(item["name"] == "Alice" and "personality" in item["stale"] for item in stale_readiness["checks"]["characters"]["stale_asset_packs"])

    after = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False}).json()
    assert after["checks"]["characters"]["missing_asset_packs"] == []
    assert not any(item["code"] == "missing_character_asset_pack" for item in after["blockers"])


def test_character_turnaround_album_freeze_clears_readiness_blocker(setup):
    client, db, path = setup
    from src.services.character_identity_service import CharacterIdentityService

    project = db.query(Project).filter(Project.id == 1).one()
    scene = db.query(Scene).filter(Scene.project_id == 1).one()
    scene.character_name = "Alice"
    scene.visual_description = "Alice stands by the table and opens the sealed letter."
    project.script = json.dumps({"scenes": [{"scene_number": 1, "characters": ["Alice"]}]})
    spec = CharacterIdentityService().build_identity_spec("Alice", "lead", project_id=1)
    character = Character(
        project_id=1,
        name="Alice",
        appearance=spec["identity_anchor"],
        visual_description=json.dumps(spec),
    )
    db.add(character)
    db.commit()
    db.refresh(character)
    views = reviewed_views(character)

    before = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False}).json()
    assert any(item["name"] == "Alice" for item in before["checks"]["characters"]["missing_turnaround_albums"])
    assert any(item["code"] == "missing_character_turnaround_album" for item in before["blockers"])

    frozen = client.post(
        f"/api/projects/1/characters/{character.id}/freeze-turnaround-album",
        json={"views": views, "notes": "approved production character sheet"},
    )
    assert frozen.status_code == 200, frozen.text
    assert frozen.json()["status"] == "frozen"
    assert frozen.json()["album"]["views"]["front"]["path"] == views["front"]
    restored=client.get(f"/api/projects/1/characters/{character.id}/asset-pack").json()["turnaround"]
    assert restored["status"]=="valid" and len(restored["verified_views"])==8
    assert restored["views"]["front"]==views["front"]

    after = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False}).json()
    assert after["checks"]["characters"]["missing_turnaround_albums"] == []
    assert not any(item["code"] == "missing_character_turnaround_album" for item in after["blockers"])


def test_generate_turnaround_album_can_freeze_generated_views(setup, monkeypatch):
    client, db, path = setup
    from src.services.character_identity_service import CharacterIdentityService
    from src.services.character_turnaround_album import PRODUCTION_TURNAROUND_VIEWS

    generated = []

    class FakeTurnaroundGenerator:
        def generate_turnaround_album(self, **kwargs):
            generated.append(kwargs)
            selected = reviewed_views(character)
            return {
                "success": True,
                "selected_views": selected,
                "candidate_images": {view: [image] for view, image in selected.items()},
                "quality_reports": {view: {"status": "passed"} for view in selected},
            }

    monkeypatch.setattr("src.api.routes.characters.CharacterReferenceAutoGenerator", FakeTurnaroundGenerator)
    spec = CharacterIdentityService().build_identity_spec("Alice", "lead", project_id=1)
    character = Character(
        project_id=1,
        name="Alice",
        appearance=spec["identity_anchor"],
        visual_description=json.dumps(spec),
    )
    db.add(character)
    db.commit()
    db.refresh(character)
    reviewed_views(character)

    response = client.post(
        f"/api/projects/1/characters/{character.id}/generate-turnaround-album",
        json={"count_per_view": 2, "freeze_album": True},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert set(payload["selected_views"]) == set(PRODUCTION_TURNAROUND_VIEWS)
    assert payload["album"]["status"] == "frozen"
    assert payload["album"]["views"]["side"]["path"].endswith("turnaround_side_selected.png")
    assert generated[0]["identity_spec"] == spec


def test_generate_turnaround_album_refuses_unreviewed_auto_freeze(setup, monkeypatch):
    client, db, _ = setup
    from src.services.character_identity_service import CharacterIdentityService

    class FakeTurnaroundGenerator:
        def generate_turnaround_album(self, **kwargs):
            return {
                "success": True,
                "selected_views": {"front": "reference.png"},
                "candidate_images": {"front": ["reference.png"]},
                "quality_reports": {"front": {"status": "not_reviewed"}},
            }

    monkeypatch.setattr("src.api.routes.characters.CharacterReferenceAutoGenerator", FakeTurnaroundGenerator)
    spec = CharacterIdentityService().build_identity_spec("Alice", "lead", project_id=1)
    character = Character(project_id=1, name="Alice", appearance=spec["identity_anchor"], visual_description=json.dumps(spec))
    db.add(character)
    db.commit()
    db.refresh(character)
    reviewed_views(character)
    response = client.post(
        f"/api/projects/1/characters/{character.id}/generate-turnaround-album",
        json={"count_per_view": 1, "freeze_album": True},
    )
    assert response.status_code == 409
    assert "front" in response.json()["detail"]


def test_production_readiness_reports_spatial_continuity_plan(setup):
    client, db, _ = setup
    from src.services.character_identity_service import CharacterIdentityService

    project = db.query(Project).filter(Project.id == 1).one()
    scene = db.query(Scene).filter(Scene.project_id == 1).one()
    scene.character_name = "Alice"
    scene.visual_description = "Alice hands the sealed letter to Bob across the office table."
    project.script = json.dumps({"scenes": [{"scene_number": 1, "characters": ["Alice", "Bob"]}]})
    service = CharacterIdentityService()
    for name in ("Alice", "Bob"):
        spec = service.build_identity_spec(name, "lead", project_id=1)
        db.add(Character(
            project_id=1,
            name=name,
            appearance=spec["identity_anchor"],
            visual_description=json.dumps(spec),
        ))
    db.commit()

    response = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False})

    assert response.status_code == 200, response.text
    payload = response.json()
    spatial = payload["checks"]["spatial_continuity"]
    assert spatial["status"] == "planned"
    assert spatial["asset_pack"]["status"] == "missing"
    assert spatial["asset_pack"]["control_gaps"] == []
    assert spatial["status"] == "planned"
    assert any(item["action"] == "refreeze_spatial_plan" for item in payload["repair_actions"])
    assert any(item["code"] == "missing_spatial_asset_pack" for item in payload["blockers"])
    assert spatial["scenes"][0]["shot_scale"] == "medium two-shot"
    assert spatial["scenes"][0]["character_positions"] == {"Alice": "frame left", "Bob": "frame right"}


def test_spatial_plan_freeze_clears_readiness_spatial_asset_blocker(setup):
    client, db, _ = setup
    project = db.query(Project).filter(Project.id == 1).one()
    scene = db.query(Scene).filter(Scene.project_id == 1).one()
    scene.visual_description = "Alice hands the sealed letter to Bob across the office table."
    project.script = json.dumps({"scenes": [{"scene_number": 1, "characters": ["Alice", "Bob"]}]})
    from src.services.character_identity_service import CharacterIdentityService
    service = CharacterIdentityService()
    for name in ("Alice", "Bob"):
        spec = service.build_identity_spec(name, "lead", project_id=1)
        db.add(Character(
            project_id=1,
            name=name,
            appearance=spec["identity_anchor"],
            visual_description=json.dumps(spec),
        ))
    db.commit()

    before = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False}).json()
    assert before["checks"]["spatial_continuity"]["asset_pack"]["status"] == "missing"
    assert any(item["code"] == "missing_spatial_asset_pack" for item in before["blockers"])

    frozen = client.post("/api/projects/1/freeze-spatial-plan", json={"notes": "approved blocking"})
    assert frozen.status_code == 200, frozen.text
    assert frozen.json()["status"] == "frozen"
    assert frozen.json()["asset_pack"]["scenes"][0]["control_references"]["pose_reference_prompt"]

    after = client.get("/api/projects/1/production-readiness", params={"include_engine_preflight": False}).json()
    spatial_after = after["checks"]["spatial_continuity"]["asset_pack"]
    assert spatial_after["status"] == "stale"
    assert any(gap["control_type"] == "character_turnaround" for gap in spatial_after["control_gaps"])
    assert any(item["code"] == "stale_spatial_asset_pack" for item in after["blockers"])


def test_reference_upload_and_signed_media_access(setup):
    client, db, path = setup
    c = client.post("/api/projects/1/characters", json={"name": "Actor"}).json()
    image = io.BytesIO()
    Image.new("RGB", (64, 64), "green").save(image, format="PNG")
    response = client.post(f"/api/projects/1/characters/{c['id']}/reference", files={"file": ("../../escape.png", image.getvalue(), "image/png")})
    assert response.status_code == 200, response.text
    assert not (path / "escape.png").exists()
    media = client.get("/api/projects/1/media-url", params={"path": response.json()["image_path"]})
    assert media.status_code == 200, media.text
    assert client.get(media.json()["url"]).headers["content-type"].startswith("image/")
    assert client.get("/api/projects/1/media-url", params={"path": "../outside.txt"}).status_code == 404
    mov_path = path / "storage" / "projects" / "1" / "videos" / "preview.mov"
    mov_path.parent.mkdir(parents=True, exist_ok=True)
    mov_path.write_bytes(b"mov-preview")
    mov_media = client.get("/api/projects/1/media-url", params={"path": str(mov_path)})
    assert mov_media.status_code == 200, mov_media.text
    assert client.get(mov_media.json()["url"]).content == b"mov-preview"
    from src.services.generation_review import file_hash
    pinned = {"path": str(mov_path), "expected_sha256": file_hash(mov_path)}
    assert client.get("/api/projects/1/media-url", params=pinned).status_code == 200
    mov_path.write_bytes(b"mov-changed")
    assert client.get("/api/projects/1/media-url", params=pinned).status_code == 409
    assert client.get("/api/projects/1/media-url", params={**pinned, "expected_sha256": "bad"}).status_code == 422
    assert client.get(mov_media.json()["url"] + "&download=true").status_code == 409
    refreshed = client.get("/api/projects/1/media-url", params={"path": str(mov_path)})
    assert client.get(refreshed.json()["url"]).content == b"mov-changed"
    assert client.get("/storage/characters/1/1/reference_1.png").status_code == 404
    expired = create_access_token({"kind": "media", "project_id": 1, "path": response.json()["image_path"]}, timedelta(seconds=-1))
    assert client.get("/api/media", params={"token": expired}).status_code == 401
    refresh_media = create_refresh_token({"kind": "media", "project_id": 1, "path": response.json()["image_path"]})
    assert client.get("/api/media", params={"token": refresh_media}).status_code == 401
    malformed_media = create_access_token({"kind": "media", "project_id": "not-an-int", "path": response.json()["image_path"]})
    assert client.get("/api/media", params={"token": malformed_media}).status_code == 401
    assert client.post(f"/api/projects/1/characters/{c['id']}/reference", files={"file": ("bad.png", b"bad", "image/png")}).status_code == 400


def test_upload_bgm_failure_leaves_no_partial_file(setup, monkeypatch):
    client, _, root = setup

    def fail_copy(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("src.api.routes.projects.shutil.copyfileobj", fail_copy)
    with pytest.raises(OSError):
        client.post(
            "/api/projects/1/bgm",
            files={"file": ("tension.mp3", io.BytesIO(b"fake music"), "audio/mpeg")},
        )

    assert not (root / "storage" / "projects" / "1" / "music" / "bgm.mp3").exists()


def test_motion_edits_retain_opening_frame_and_reject_stale_updates(setup):
    client, db, _ = setup
    scene = db.query(Scene).one()
    scene.audio_path = "voice.wav"
    scene.audio_duration = 1.1
    scene.image_prompt = "sealed letter"
    Image.new("RGB", (64, 64), "blue").save(scene.image_path)
    db.query(Project).one().final_video_path = "final.mp4"
    db.commit()
    url = "/api/projects/1/scenes/1"
    tracks = [{"points": [{"x": 0.2, "y": 0.2, "t": 0}, {"x": 0.7, "y": 0.3, "t": 1}]}]
    payload = {"visual_description": scene.visual_description, "dialogue": scene.dialogue,
               "characters": [], "shot_spec": {"motion_tracks": tracks}, "previous_motion_tracks": []}
    result = client.put(url, json=payload)
    assert result.status_code == 200, result.text
    db.expire_all()
    assert scene.image_path == "old.png" and scene.image_prompt == "sealed letter"
    assert scene.audio_path == "voice.wav" and scene.audio_duration == 1.1
    assert not scene.video_path and not scene.project.final_video_path
    assert scene.shot_spec["motion_tracks"] == tracks
    assert client.put(url, json={**payload, "previous_motion_tracks": tracks,
                                 "visual_description": "cloud"}).status_code == 409
    assert client.put(url, json={**payload, "previous_motion_tracks": tracks,
                                 "shot_spec": {"motion_tracks": tracks, "duration_seconds": 2}}).status_code == 200
    db.expire_all()
    assert scene.image_path == "old.png" and scene.audio_path == "voice.wav"
    from src.services.motion_tracks import require_scene_opening
    require_scene_opening(scene)
    Image.new("RGB", (64, 64), "green").save(scene.image_path)
    with pytest.raises(ValueError, match="首帧已改变"):
        require_scene_opening(scene)
    assert client.put(url, json={**payload, "previous_motion_tracks": tracks}).status_code == 409
    assert client.put(url, json=payload).status_code == 409
    payload.pop("previous_motion_tracks")
    for proposal in [None, {}, {"motion_tracks": []}]:
        assert client.put(url, json={**payload, "shot_spec": proposal}).status_code == 409
    assert client.get("/api/projects/1").json()["scenes"][0]["shot_spec"]["motion_tracks"] == tracks
    payload.update(previous_motion_tracks=tracks, shot_spec={"motion_tracks": []})
    assert client.put(url, json=payload).status_code == 200
    db.expire_all()
    assert scene.shot_spec["motion_tracks"] == [] and scene.image_path == "old.png"
    assert client.put(url, json=payload).status_code == 409
    payload.update(previous_motion_tracks=[], visual_description="A cloud")
    assert client.put(url, json=payload).status_code == 200
    db.expire_all()
    assert not scene.image_path and not scene.audio_path


def test_auto_rewrites_cannot_discard_tracks(setup):
    from src.services.script_generator import ScriptGenerator, ScriptParseError
    from src.services.shot_decomposition_service import ShotDecompositionError, ShotDecompositionService

    _, db, _ = setup
    project = db.query(Project).one()
    scene = db.query(Scene).one()
    tracks = [{"points": [{"x": 0.2, "y": 0.2, "t": 0}, {"x": 0.7, "y": 0.3, "t": 1}]}]
    script = {"scenes": [{"scene_number": 1, "shot_spec": {"motion_tracks": tracks}}]}
    project.script = json.dumps(script)
    db.commit()
    with pytest.raises(ShotDecompositionError, match="运动轨迹"):
        ShotDecompositionService(db).apply(project, scene)
    generator = object.__new__(ScriptGenerator)
    generator.db = db
    generator.project_manager = Mock()
    generator.project_manager.get_project.return_value = project
    with pytest.raises(ScriptParseError, match="运动轨迹"):
        generator.repair_script_for_review(project, script, {}, None)
    with pytest.raises(ValueError, match="运动轨迹"):
        generator.regenerate_scene(1, 1)
    assert scene.image_path == "old.png" and scene.shot_spec["motion_tracks"] == tracks


def test_union_reference_upload_is_project_scoped_and_edit_preserves_media(setup):
    import shutil
    import subprocess
    from pathlib import Path

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg required")
    client, db, root = setup
    source = root / "action.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=s=160x96:r=25:d=2",
                    "-c:v", "libx264", str(source)], check=True)
    url = "/api/projects/1/motion-references"
    upload = {"file": ("../../action.mp4", source.read_bytes(), "video/mp4")}
    result = client.post(url, files=upload)
    assert result.status_code == 200, result.text
    data = result.json()
    assert (data["width"], data["height"], data["duration_seconds"]) == (160, 96, 2)
    path = Path(data["motion_reference_video"])
    assert path == root / "storage" / "projects" / "1" / "motion-references" / (data["sha256"] + ".mp4")
    assert path.read_bytes() == source.read_bytes()
    assert client.post(url, files=upload).json() == data
    scene = db.query(Scene).one()
    scene.audio_path = "approved.wav"
    db.commit()
    edit = "/api/projects/1/scenes/1"
    payload = {"visual_description": scene.visual_description, "dialogue": scene.dialogue, "characters": [],
               "shot_spec": {"shot_role": "action", "union_control": "pose", "motion_reference_video": str(path)}}
    assert client.put(edit, json=payload).status_code == 200
    db.expire_all()
    assert scene.image_path == "old.png" and scene.audio_path == "approved.wav" and not scene.video_path
    assert scene.shot_spec["union_control"] == "pose"
    assert client.put(edit, json={**payload, "shot_spec": None}).status_code == 409
    payload.update(previous_union_control="pose", previous_motion_reference_video=str(path))
    payload["shot_spec"]["union_control"] = "depth"
    assert client.put(edit, json=payload).status_code == 200
    assert client.put(edit, json=payload).status_code == 409
    payload["previous_union_control"] = "depth"
    outside = root / path.name
    outside.write_bytes(path.read_bytes())
    payload["shot_spec"]["motion_reference_video"] = str(outside)
    assert client.put(edit, json=payload).status_code == 422
    payload["shot_spec"]["motion_reference_video"] = str(path)
    path.write_bytes(b"changed")
    assert client.put(edit, json=payload).status_code == 422
    assert client.put(edit, json={**payload, "shot_spec": None}).status_code == 200
    client.headers["Authorization"] = "Bearer " + create_access_token({"sub": "2"})
    assert client.post(url, files=upload).status_code == 404


@pytest.mark.parametrize("name,data", [("video.mp4", b""), ("video.mp4", b"bad"), ("video.exe", b"bad"),
                                      ("big.mp4", b"12345")])
def test_union_bad_upload_leaves_no_files(setup, monkeypatch, name, data):
    client, _, root = setup
    monkeypatch.setattr("src.services.union_reference.MAX_UPLOAD_BYTES", 4)
    result = client.post("/api/projects/1/motion-references", files={"file": (name, data, "video/mp4")})
    assert result.status_code == 422
    assert not list((root / "storage/projects/1/motion-references").glob("*"))


def test_diagnostic_scene_reports_not_scored(setup):
    client,db,_=setup
    scene=db.query(Scene).filter(Scene.project_id==1).one()
    source=storage_manager.get_project_path(1)/'media_smoke'/'probe.png'
    source.parent.mkdir(parents=True,exist_ok=True);source.write_bytes(b'probe')
    scene.image_path=str(source);db.commit()
    source.with_suffix('.quality.json').write_text(json.dumps({'status':'needs_review','repair_queue':[{'scene_number':1,'action':'manual_preview_only','priority':'high','stage':'image'}]}),encoding='utf-8')
    response=client.get('/api/projects/1/production-readiness',params={'include_engine_preflight':False})
    assert response.status_code==200,response.text
    payload=response.json()
    assert any(item['code']=='diagnostic_keyframes_preview_only' for item in payload['warnings'])
    assert payload['checks']['project_generation_quality']['repair_queue_total']==0


def test_trial_inventory_distinguishes_eight_ready_scenes_from_eight_other_states(setup, monkeypatch):
    from src.services.local_previews import scene_signature, record_preview

    client, db, _ = setup
    monkeypatch.setattr("src.api.routes.media.local_device", lambda _: None)
    root = storage_manager.get_project_path(1).resolve()
    folder = root / "previews"
    folder.mkdir()
    original = db.query(Scene).one()
    for n in range(1, 17):
        scene = original if n == 1 else Scene(project_id=1, scene_number=n, visual_description=f"shot {n}")
        db.add(scene)
        db.flush()
        if n == 16:
            continue
        frame = root / f"{n}.png"
        frame.write_bytes(f"frame {n}".encode())
        scene.image_path = str(frame)
        if n == 15:
            continue
        path = folder / f"scene_{scene.id}_{uuid4()}.mp4"
        path.write_bytes(f"take {n}".encode())
        signature = scene_signature(scene)
        if n == 1:
            path.with_suffix(".source.json").write_text(json.dumps({"signature": signature}))
        elif n == 9:
            record_preview(path, "other")
        elif n == 10:
            record_preview(path, signature, rejection="flash", trimmable=True, trim_frames=(6, 30))
        elif n == 11:
            record_preview(path, signature, rejection="tearing")
        elif n == 12:
            path.with_suffix(".source.json").write_text(json.dumps({"signature_version": 1, "signature": signature}))
        elif n == 13:
            continue
        else:
            record_preview(path, signature)
            if n == 14:
                path.write_bytes(b"replacement")
    db.commit()
    result = client.get("/api/projects/1/local-previews")
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["preview_scene_count"] == 8 and data["scene_count"] == 16
    assert [row["state"] for row in data["inventory"]] == ["ready"] * 8 + [
        "outdated", "trimmable", "rejected", "incompatible", "unverified", "unverified", "missing", "missing_frame",
    ]
    assert len(data["takes"]) == 9
    assert [(t["number"], t["trim_frames"]) for t in data["takes"] if t.get("trim_warning")] == [(10, [6, 30])]

    # Editing the first eight shots must not block a later batch for the missing one.
    (folder / "edit-preview.mp4").write_bytes(b"first cut")
    (folder / "reels.json").write_text('[{"file":"edit-preview.mp4"}]')
    submit = Mock()
    monkeypatch.setattr("src.tasks.video_tasks.preview_scene_video_task.apply_async", submit)
    for row in data["inventory"][:-1]:
        response = client.post(f"/api/projects/1/scenes/{row['number']}/local-preview", json={
            "signature_version": data["signature_version"], "revision": row["revision"], "only_missing": True,
        })
        assert response.status_code == (202 if row["number"] == 15 else 409), response.text
    submit.assert_called_once()
    assert submit.call_args.kwargs["args"][1] == db.query(Scene).filter_by(scene_number=15).one().id


def test_trial_submission_reuses_gpu_job_recovers_receipt_and_guards_reshoots(setup, monkeypatch):
    from celery.exceptions import Ignore
    from src.api.auth import decode_access_token
    from src.services import preview_jobs
    from src.services.local_previews import record_preview
    from src.tasks import video_tasks

    client, db, _ = setup
    scene = db.query(Scene).one()
    frame = storage_manager.get_project_path(1) / "opening.png"
    frame.write_bytes(b"image")
    scene.image_path = str(frame)
    db.commit()
    monkeypatch.setattr("src.api.routes.media.local_device", lambda _: None)
    submit = Mock()
    task = video_tasks.preview_scene_video_task
    monkeypatch.setattr(task, "apply_async", submit)
    url = "/api/projects/1/scenes/1/local-preview"
    catalog = client.get("/api/projects/1/local-previews").json()
    assert catalog["guarded_submissions"]
    revision = catalog["inventory"][0]["revision"]
    body = {"signature_version": catalog["signature_version"], "revision": revision, "only_missing": True}
    assert client.post(url, json={**body, "signature_version": 1}).status_code == 409
    assert client.post(url, json={**body, "revision": "a"*64}).status_code == 409
    submit.assert_not_called()
    submit.side_effect = ConnectionError("offline")
    assert client.post(url, json=body).status_code == 503
    submit.reset_mock(side_effect=True)
    response = client.post(url, json=body)
    assert response.status_code == 202, response.text
    token = response.json()["preview_token"]
    reused = client.post(url).json()
    assert reused["reused"]
    job_id = decode_access_token(token)["job_id"]
    assert decode_access_token(reused["preview_token"])["job_id"] == job_id
    submit.assert_called_once()
    args = submit.call_args.kwargs
    assert args["kwargs"] == {"managed": True} and args["task_id"] == job_id
    path = preview_jobs.trial_path(1, scene.id, job_id)

    def generate(*_args):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"first result")
        record_preview(path, revision)
        return {"scene_id": scene.id, "video_path": str(path), "reviewed": False}

    render = Mock(side_effect=generate)
    monkeypatch.setattr(video_tasks, "_render_local_preview", render)
    task.push_request(id=job_id)
    try:
        task.run(*args["args"], **args["kwargs"])
        with pytest.raises(Ignore):
            task.run(*args["args"], **args["kwargs"])
        render.assert_called_once()
    finally:
        task.pop_request()
    # A completed job is recoverable even after the short-lived Celery result has disappeared.
    monkeypatch.setattr("celery.result.AsyncResult", lambda *_a, **_k: pytest.fail("unexpected broker read"))
    status = client.get(url, params={"preview_token": token})
    assert status.json() == {"status": "completed", "video_path": str(path), "reviewed": False}
    assert client.post(url, json=body).status_code == 409
    # Script page and old tabs never gave explicit permission to reshoot.
    assert client.post(url).status_code == 409
    assert client.post(url, json={**body, "only_missing": "false"}).status_code == 422
    assert client.post(url, json={"revision": revision, "signature_version": body["signature_version"]}).status_code == 409
    assert submit.call_count == 1
    path.write_bytes(b"replacement")
    assert client.get(url, params={"preview_token": token}).json()["status"] == "failed"
    assert client.post(url, json=body).status_code == 409
    assert client.post(url, json={**body, "only_missing": False}).status_code == 202
    assert submit.call_count == 2
    frame.write_bytes(b"changed opening")
    assert client.post(url, json=body).status_code == 409
    assert client.get(url, params={"preview_token": token}).json()["status"] == "failed"


def test_ready_cache_invalidated_by_successful_character_edit(setup, monkeypatch):
    from src.services import production_readiness

    client, db, _ = setup
    character = Character(project_id=1, name="Alice", personality="before", appearance="lead")
    db.add(character)
    db.commit()
    character_id = character.id
    calls = []

    def inspect(service, project_id, **kwargs):
        calls.append(project_id)
        return {"status": "ready", "checks": {"personality": service.db.query(Character).one().personality}}

    production_readiness.clear_production_readiness_cache()
    monkeypatch.setattr(production_readiness.ProductionReadinessService, "build_report", inspect)
    def read():
        response = client.get("/api/projects/1/production-readiness?include_engine_preflight=false")
        assert response.status_code == 200
        return response.json()["checks"]["personality"]

    try:
        assert read() == read() == "before"
        assert calls == [1]
        path = f"/api/projects/1/characters/{character_id}"
        assert client.patch(path, json={"name": " "}).status_code == 422
        assert read() == "before"
        assert calls == [1]
        assert client.patch(path, json={"personality": "after"}).status_code == 200
        assert read() == "after"
        assert calls == [1, 1]
    finally:
        production_readiness.clear_production_readiness_cache()


def test_trial_frame_compares_saved_revision_before_and_after_generation(setup, monkeypatch):
    from pathlib import Path
    from src.services.local_previews import trial_frame_path
    from src.utils.atomic_json import json_update_lock

    client, db, _ = setup
    scene = db.query(Scene).one()
    scene.image_path = None
    scene.image_prompt = "A sealed envelope"
    db.commit()
    target = trial_frame_path(scene)
    monkeypatch.setattr("src.api.routes.media.local_device", lambda _: {"remaining": 0})
    service = Mock()
    monkeypatch.setattr("src.services.comfyui_service.ComfyUIService", lambda **_: service)
    url = "/api/projects/1/local-previews/frames/1"
    catalog = "/api/projects/1/local-previews"

    def revision():
        row = client.get(catalog).json()["inventory"][0]
        return row["frame_revision"]

    def draw(**kwargs):
        Image.new("RGB", (64, 96), "red").save(kwargs["output_path"])

    service.generate_image.side_effect = draw
    body = {"prompt": "A sealed envelope", "frame_revision": revision(), "only_missing": True}
    with json_update_lock(storage_manager.base_path / "preview-jobs" / "frames"):
        assert client.post(url, json=body).status_code == 409
    service.generate_image.assert_not_called()
    assert client.post(url, json=body).status_code == 200
    first = target.read_bytes()
    current = revision()
    assert current and current != body["frame_revision"]
    for stale in (body, {**body, "frame_revision": current}, {**body, "only_missing": False},
                  {"prompt": "A different draft", "only_missing": False}):
        assert client.post(url, json=stale).status_code == 409
    service.generate_image.assert_called_once()

    def replace_during_generation(**kwargs):
        draw(**kwargs)
        target.write_bytes(b"newer result")

    service.generate_image.side_effect = replace_during_generation
    manual = {**body, "only_missing": False, "frame_revision": current}
    assert client.post(url, json=manual).status_code == 409
    assert target.read_bytes() == b"newer result"
    assert not list(target.parent.glob("draft-*.png"))

    service.generate_image.side_effect = draw
    assert client.post(url, json={**manual, "frame_revision": revision()}).status_code == 200
    assert target.read_bytes() == first
    assert scene.image_path is None

    def edit_during_generation(**kwargs):
        Path(kwargs["output_path"]).write_bytes(b"new draft")
        scene.visual_description = "Changed while rendering"
        db.commit()

    service.generate_image.side_effect = edit_during_generation
    assert client.post(url, json={**manual, "frame_revision": revision()}).status_code == 409
    assert target.read_bytes() == first
    assert not list(target.parent.glob("draft-*.png"))


@pytest.mark.parametrize("failure", ["offline", "pending", "stale-failure"])
def test_managed_preview_keeps_live_worker_state_during_backend_outages(setup, monkeypatch, failure):
    from src.services import preview_jobs
    from src.tasks import video_tasks

    client, db, _ = setup
    scene = db.query(Scene).one()
    frame = storage_manager.get_project_path(1) / "opening.png"
    frame.write_bytes(b"opening")
    scene.image_path = str(frame)
    db.commit()
    submit = Mock()
    monkeypatch.setattr(video_tasks.preview_scene_video_task, "apply_async", submit)
    result = Mock(return_value=SimpleNamespace(state="PENDING", result=None))
    if failure == "offline":
        result.side_effect = ConnectionError("connection lost")
    if failure == "stale-failure":
        result.return_value = SimpleNamespace(state="FAILURE", result=ValueError("old worker"))
    monkeypatch.setattr("celery.result.AsyncResult", result)
    url = "/api/projects/1/scenes/1/local-preview"
    token = client.post(url).json()["preview_token"]
    params = {"preview_token": token}
    job_id = submit.call_args.kwargs["task_id"]
    if failure == "offline":
        assert client.get(url, params=params).json()["status"] == "queued"
    with preview_jobs.worker_claim(1, scene.id, job_id, submit.call_args.kwargs["args"][2]) as granted:
        assert granted
        assert client.get(url, params=params).json()["status"] == "running"
        reused = client.post(url).json()
        assert reused["reused"] and reused["status"] == "running"
        submit.assert_called_once()
    assert client.get(url, params=params).json()["status"] == "failed"
    assert client.post(url).json()["reused"] is False
    assert submit.call_count == 2


def test_preview_status_race_cannot_release_a_newly_claimed_worker(setup, monkeypatch):
    from contextlib import ExitStack
    from src.services import preview_jobs
    from src.tasks import video_tasks

    client, db, _ = setup
    scene = db.query(Scene).one()
    frame = storage_manager.get_project_path(1) / "opening.png"
    frame.write_bytes(b"opening")
    scene.image_path = str(frame)
    db.commit()
    submit = Mock()
    monkeypatch.setattr(video_tasks.preview_scene_video_task, "apply_async", submit)
    url = "/api/projects/1/scenes/1/local-preview"
    token = client.post(url).json()["preview_token"]
    task = submit.call_args.kwargs
    with ExitStack() as locks:
        def read_result(*args, **kwargs):
            assert locks.enter_context(preview_jobs.worker_claim(1, scene.id, task["task_id"], task["args"][2]))
            return SimpleNamespace(state="REVOKED", result="outdated backend")

        monkeypatch.setattr("celery.result.AsyncResult", read_result)
        assert client.get(url, params={"preview_token": token}).json()["status"] == "running"
        assert client.post(url).json()["reused"]
        submit.assert_called_once()


@pytest.mark.parametrize("outcome", ["ready", "rejected", "interrupted"])
def test_preview_poll_between_receipt_and_mp4_keeps_the_live_job(setup, monkeypatch, outcome):
    from src.services import preview_jobs
    from src.services.local_previews import record_preview
    from src.tasks.video_tasks import preview_scene_video_task

    client, db, _ = setup
    scene = db.query(Scene).one()
    frame = storage_manager.get_project_path(1) / "opening.png"
    frame.write_bytes(b"opening")
    scene.image_path = str(frame)
    db.commit()
    submit = Mock()
    monkeypatch.setattr(preview_scene_video_task, "apply_async", submit)
    monkeypatch.setattr("celery.result.AsyncResult", lambda *_a, **_k: pytest.fail("unexpected broker read"))
    url = "/api/projects/1/scenes/1/local-preview"
    params = {"preview_token": client.post(url).json()["preview_token"]}
    job = submit.call_args.kwargs
    job_id, signature = job["task_id"], job["args"][2]
    final = preview_jobs.trial_path(1, scene.id, job_id)
    final.parent.mkdir(parents=True, exist_ok=True)
    staged = final.with_name(".staged.mp4")
    staged.write_bytes(b"trial")
    record_preview(staged, signature, rejection="flash" if outcome == "rejected" else "")

    with preview_jobs.worker_claim(1, scene.id, job_id, signature) as granted:
        assert granted
        staged.with_suffix(".source.json").replace(final.with_suffix(".source.json"))
        # Stop at the publication boundary, while the actual worker lock is held.
        assert client.get(url, params=params).json() == {"status": "running"}
        assert client.post(url).json()["reused"]
        if outcome != "interrupted":
            staged.replace(final)
    result = client.get(url, params=params).json()
    assert result["status"] == ("completed" if outcome == "ready" else "failed")
    if outcome == "rejected":
        assert result["take_rejected"] and result["error"] == "flash"
    submit.assert_called_once()


def test_preview_duration_change_retires_old_take_without_automatic_reshoot(setup, monkeypatch):
    from src.config import settings
    from src.services.local_previews import record_preview
    from src.tasks.video_tasks import preview_scene_video_task

    client, db, _ = setup
    scene = db.query(Scene).one()
    root = storage_manager.get_project_path(1)
    frame = root / "opening.png"
    frame.write_bytes(b"opening")
    scene.image_path = str(frame)
    db.commit()
    monkeypatch.setattr("src.api.routes.media.local_device", lambda _: None)
    submit = Mock()
    monkeypatch.setattr(preview_scene_video_task, "apply_async", submit)
    monkeypatch.setattr(settings, "GENERATION_VIDEO_PREVIEW_SECONDS", 3.6)
    url = "/api/projects/1/scenes/1/local-preview"
    catalog = "/api/projects/1/local-previews"
    data = client.get(catalog).json()
    original = data["inventory"][0]["revision"]
    clip = root / "previews" / f"scene_{scene.id}_{uuid4()}.mp4"
    clip.parent.mkdir(exist_ok=True)
    clip.write_bytes(b"initial cut")
    record_preview(clip, original)
    assert client.get(catalog).json()["inventory"][0]["state"] == "ready"

    monkeypatch.setattr(settings, "GENERATION_VIDEO_PREVIEW_SECONDS", 1.5)
    updated = client.get(catalog).json()
    row = updated["inventory"][0]
    assert row["state"] == "outdated" and row["revision"] != original
    assert not updated["takes"] and len(updated["clips"]) == 1
    body = {"signature_version": data["signature_version"], "revision": original, "only_missing": False}
    assert client.post(url, json=body).status_code == 409
    assert client.post(url, json={**body, "revision": row["revision"], "only_missing": True}).status_code == 409
    submit.assert_not_called()
    assert client.post(url, json={**body, "revision": row["revision"]}).status_code == 202
    submit.assert_called_once()
    assert clip.read_bytes() == b"initial cut"
