import json
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.api.routes import media
from src.services.local_previews import local_device, preview_catalog


def test_preview_catalog_separates_edits_and_clips_by_scene(tmp_path):
    root = tmp_path / "previews"
    root.mkdir()
    (root / "edit.mp4").write_bytes(b"sample")
    (root / f"scene_11_{uuid4()}.mp4").write_bytes(b"raw")
    (root / f"scene_12_{uuid4()}.mp4").write_bytes(b"other")
    (root / "empty.mp4").touch()
    (root / "reels.json").write_text('[{"file":"edit.mp4","title":"cut"},{"file":"../escape.mp4"},'
                                     '{"file":"edit.mp4"},{"file":"empty.mp4"},{"file":"edit.json"}]')
    (tmp_path / "escape.mp4").write_bytes(b"excluded")
    clips = preview_catalog(tmp_path, {11: 3})
    assert [c["title"] for c in clips] == ["cut", "第 3 镜"]
    (root / "reels.json").write_text("invalid")
    assert len(preview_catalog(tmp_path, {11: 3})) == 1


def test_local_previews_excludes_other_projects(monkeypatch):
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = None
    monkeypatch.setattr(media, "local_device", lambda _: pytest.fail("device probed before project check"))
    with pytest.raises(HTTPException) as exc:
        media.local_previews(2, SimpleNamespace(id=3), db)
    assert exc.value.status_code == 404


def test_local_device_skips_external_services_and_reports_live_memory(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr("src.services.local_previews.httpx.Client", client)
    assert local_device("https://example.org") is None
    client.assert_not_called()
    response = client.return_value.__enter__.return_value.get.return_value
    response.json.return_value = {"devices": [{"name": "cuda:0 Test : allocator", "vram_total": 12 * 2**30}]}
    assert local_device("http://127.0.0.1:8188") == {"name": "cuda:0 Test", "vram_gb": 12}
    response.json.side_effect = [
        {"devices": [{"name": "cuda:0 Test", "vram_total": 12 * 2**30}]},
        {"exec_info": {"queue_remaining": 2}},
    ]
    assert local_device("http://127.0.0.1:8188")["remaining"] == 2
    response.json.side_effect = None
    response.json.return_value = {}
    assert local_device("http://127.0.0.1:8188") is None


def test_reel_chapters_reject_invalid_positions(tmp_path):
    folder = tmp_path / "previews"
    folder.mkdir()
    (folder / "edit.mp4").write_bytes(b"edited")
    chapters = [{"title": "slide", "seconds": x} for x in [0, 3.6, -3, "9", True, 999999]]
    (folder / "reels.json").write_text(json.dumps([{"file": "edit.mp4", "chapters": chapters}]))
    assert preview_catalog(tmp_path, {})[0]["chapters"] == chapters[:2]


def test_script_coverage_ignores_imports_old_scene_ids_and_duplicate_versions(tmp_path, monkeypatch):
    folder = tmp_path / "projects" / "6" / "previews"
    (folder / "takes").mkdir(parents=True)
    (folder / "takes" / "bonus.mp4").write_bytes(b"import")
    for sid in (10, 10, 99):
        name = f"scene_{sid}_{uuid4()}.mp4"
        (folder / name).write_bytes(b"raw")
        (folder / name).with_suffix(".source.json").write_text('{"signature":"current"}')
    (folder / "reels.json").write_text(json.dumps([{"file": name, "title": "stale"}]))
    (folder / f"scene_12_{uuid4()}.mp4").touch()
    db = MagicMock()
    monkeypatch.setattr("src.services.local_previews.preview_opening", lambda _: "mock.png")
    monkeypatch.setattr("src.services.local_previews.scene_signature", lambda _: "current")
    db.query.return_value.filter.return_value.all.return_value = [
        SimpleNamespace(id=sid, image_path="mock.png", scene_number=number, dialogue=line, visual_description="")
        for sid, number, line in [(10, 1, "无"), (12, 2, "问。")]
    ]
    monkeypatch.setattr(media.storage_manager, "base_path", tmp_path)
    monkeypatch.setattr(media, "local_device", lambda _: None)
    result = media.local_previews(6, SimpleNamespace(id=1), db)
    assert result["scene_count"] == 2
    assert result["preview_scene_count"] == 1
    assert len(result["takes"]) == 3
    assert [(t["scene_id"], t["line"]) for t in result["takes"] if "scene_id" in t] == [(10, ""), (10, "")]
    assert all(c["title"] != "stale" for c in result["clips"])

def test_edit_inventory_excludes_old_unverified_and_corrupt_takes(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4
    from src.services import local_previews
    scene = SimpleNamespace(id=33, image_path="mock.png", scene_number=2, visual_description="推回文件",dialogue="我不能签。")
    monkeypatch.setattr(local_previews, "preview_opening", lambda _: "mock.png")
    monkeypatch.setattr(local_previews, "scene_signature", lambda _: "current")
    root = tmp_path.resolve()
    (root / "previews").mkdir()
    clips = []
    for meta in (None, "{", '{"signature":"old"}', '{"signature":"current"}'):
        path = root / "previews" / f"scene_33_{uuid4()}.mp4"
        path.touch()
        if meta:
            path.with_suffix(".source.json").write_text(meta, encoding="utf8")
        clips.append({"path": str(path), "title": "第二镜"})
    takes, rows = local_previews.scene_inventory(root, [scene], clips)
    assert len(takes) == rows[0]["versions"] == 1
    assert takes[0]["line"] == scene.dialogue
    assert rows[0]["older"] == 3


def test_trial_frame_is_scoped_and_separate_from_production(tmp_path, monkeypatch):
    from src.services.local_previews import trial_frame_path, preview_opening, scene_signature
    import pytest
    monkeypatch.setattr(media.storage_manager, "base_path", tmp_path)
    scene = SimpleNamespace(project_id=7, id=52, visual_description="抬眼", image_prompt=None,
                            character_name="林岚", dialogue="不能签", image_path=None, project=None)
    path = trial_frame_path(scene)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"first")
    sig = scene_signature(scene)
    assert scene.image_path is None and preview_opening(scene) == path
    from src.config import settings
    monkeypatch.setattr(settings, "GENERATION_VIDEO_CFG", settings.GENERATION_VIDEO_CFG + 1)
    assert scene_signature(scene) != sig
    sig = scene_signature(scene)
    scene.shot_spec = {"continuity": "right hand"}
    assert scene_signature(scene) != sig
    sig = scene_signature(scene)
    path.write_bytes(b"second")
    assert scene_signature(scene) != sig
    scene.visual_description = "侧身"
    with pytest.raises(ValueError):
        preview_opening(scene)
    scene.image_path = str(tmp_path / "other.png")
    (tmp_path / "other.png").touch()
    with pytest.raises(ValueError):
        preview_opening(scene)


def test_bad_take_is_distinct_from_worker_outage(monkeypatch, tmp_path):
    import subprocess
    from src.services.local_previews import TrialVideoRejected, validate_trial_video

    monkeypatch.setattr(subprocess, "run", MagicMock(return_value=SimpleNamespace(returncode=1)))
    with pytest.raises(TrialVideoRejected):
        validate_trial_video(tmp_path / "broken.mp4")
    monkeypatch.setattr(subprocess, "run", MagicMock(side_effect=FileNotFoundError))
    with pytest.raises(FileNotFoundError):
        validate_trial_video(tmp_path / "broken.mp4")


def test_tearing_detection_requires_persistent_change_from_opening():
    import numpy as np
    from src.services.local_previews import horizontal_tearing
    frame = np.indices((36, 20))[1] % 2 * 150
    bands = np.indices((36, 20))[0] % 2 * 150
    assert horizontal_tearing([frame]*4 + [bands]*3)
    assert not horizontal_tearing([frame]*4 + [bands]*2 + [frame])
    assert not horizontal_tearing([bands]*8)


def test_trial_frame_owner_and_concurrent_render_guard(monkeypatch):
    from fastapi import HTTPException
    import pytest
    db = MagicMock()
    query = db.query.return_value.join.return_value.filter.return_value
    query.first.return_value = None
    body = media.TrialFrameRequest(prompt="woman reading at her desk")
    with pytest.raises(HTTPException) as error:
        media.make_trial_frame(7, 4, body, SimpleNamespace(id=1), db)
    assert error.value.status_code == 404
    query.first.return_value = SimpleNamespace(image_path=None)
    monkeypatch.setattr(media, "local_device", lambda _: {"remaining": 1})
    with pytest.raises(HTTPException) as error:
        media.make_trial_frame(7, 4, body, SimpleNamespace(id=1), db)
    assert error.value.status_code == 409


def test_worker_receipts_identify_version_mismatch_and_changed_media(tmp_path):
    from src.services.local_previews import record_preview, preview_take_status, PREVIEW_SIGNATURE_VERSION

    path = tmp_path / "trial.mp4"
    path.write_bytes(b"first")
    record_preview(path, "scene")
    sidecar = path.with_suffix(".source.json")
    assert preview_take_status(path, "scene")[0] == "ready"
    assert preview_take_status(path, "modified")[0] == "outdated"
    path.write_bytes(b"other")
    assert preview_take_status(path, "scene")[0] == "unverified"
    record_preview(path, "scene", rejection="flash", trimmable=True)
    assert preview_take_status(path, "scene") == ("trimmable", "flash")
    assert preview_take_status(path, "modified")[0] == "outdated"
    data = json.loads(sidecar.read_text())
    data["signature_version"] = PREVIEW_SIGNATURE_VERSION + 1
    sidecar.write_text(json.dumps(data))
    assert preview_take_status(path, "scene")[0] == "incompatible"
    sidecar.write_text('{"signature":"scene"}')
    assert preview_take_status(path, "scene")[0] == "ready"
    sidecar.write_text('{"signature":"scene","rejected":"bad"}')
    assert preview_take_status(path, "scene")[0] == "rejected"


def test_reservation_is_exclusive_expires_and_late_writes_cannot_clear_new_job(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from src.services import preview_jobs as jobs

    monkeypatch.setattr(jobs.storage_manager, "base_path", tmp_path)
    with ThreadPoolExecutor(6) as pool:
        rows = list(pool.map(lambda _: jobs.reserve(7, 1, "sig", True), range(12)))
    assert sum(submit for _, submit in rows) == 1 and len({key for key, _ in rows}) == 1
    job = rows[0][0]
    assert jobs.claim(7, 1, job, "sig")
    assert not jobs.claim(7, 1, job, "sig")
    with pytest.raises(jobs.PreviewConflict):
        jobs.reserve(7, 1, "modified", True)
    now = jobs.time.time()
    monkeypatch.setattr(jobs, "time", SimpleNamespace(time=lambda: now + jobs.RUN_SECONDS + 1))
    new, fresh = jobs.reserve(7, 1, "modified", True)
    assert fresh and new != job
    jobs.finish(7, 1, job, "failed")
    assert not jobs.claim(7, 1, job, "sig")
    assert jobs.claim(7, 1, new, "modified")
    assert jobs.read_receipt(jobs.receipt(7, 1))["state"] == "running"


def test_batch_reservation_ignores_reels_and_takes_from_other_scenes(tmp_path, monkeypatch):
    from src.services import preview_jobs as jobs

    monkeypatch.setattr(jobs.storage_manager, "base_path", tmp_path)
    folder = tmp_path / "projects" / "7" / "previews"
    folder.mkdir(parents=True)
    (folder / "edit-abc.mp4").write_bytes(b"partial cut")
    (folder / "reels.json").write_text('[{"file":"edit-abc.mp4","title":"partial"}]')
    (folder / f"scene_12_{uuid4()}.mp4").write_bytes(b"other shot")

    job, submitted = jobs.reserve(7, 1, "sig", only_missing=True)
    assert submitted
    assert jobs.reserve(7, 1, "sig", only_missing=True) == (job, False)
    with pytest.raises(jobs.PreviewConflict, match="已有试拍记录"):
        jobs.reserve(7, 12, "sig", only_missing=True)


@pytest.mark.parametrize("bad", [
    {"until": float("inf")}, {"until": float("nan")}, {"until": True}, {"until": -2},
    {"state": "unknown"}, {"signature": []}, {"signature": ""}, {"worker_lock": "yes"},
])
def test_invalid_reservation_cannot_grant_or_permanently_block_a_render(tmp_path, monkeypatch, bad):
    from src.services import preview_jobs as jobs

    monkeypatch.setattr(jobs.storage_manager, "base_path", tmp_path)
    path = jobs.receipt(1, 2)
    path.parent.mkdir(parents=True)
    job = {"job_id": str(uuid4()), "until": jobs.time.time() + 90, "state": "queued", "signature": "sig"}
    path.write_text(json.dumps({**job, **bad}))
    with pytest.raises(jobs.PreviewConflict):
        jobs.read_receipt(path)


def test_live_render_cannot_be_reclaimed_even_after_its_deadline(tmp_path, monkeypatch):
    from src.services import preview_jobs as jobs

    monkeypatch.setattr(jobs.storage_manager, "base_path", tmp_path)
    job, _ = jobs.reserve(7, 1, "sig", False)
    with jobs.worker_claim(7, 1, job, "sig") as granted:
        assert granted
        now = jobs.time.time()
        monkeypatch.setattr(jobs, "time", SimpleNamespace(time=lambda: now + jobs.RUN_SECONDS + 1))
        assert jobs.reserve(7, 1, "sig", False) == (job, False)
        assert jobs.current_job(7, 1)["state"] == "running"
        with pytest.raises(jobs.PreviewConflict):
            jobs.reserve(7, 1, "new", False)
        with jobs.worker_claim(7, 1, job, "sig") as duplicate:
            assert not duplicate
    assert jobs.current_job(7, 1)["state"] == "failed"
    assert jobs.reserve(7, 1, "sig", False)[1]


def test_real_worker_exit_releases_the_scene_immediately(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys
    from src.services import preview_jobs as jobs

    monkeypatch.setattr(jobs.storage_manager, "base_path", tmp_path)
    job, _ = jobs.reserve(7, 1, "sig", False)
    worker = subprocess.run([sys.executable, "-c", """
import os, sys
from pathlib import Path
from src.services import preview_jobs as jobs
jobs.storage_manager.base_path = Path(sys.argv[1])
with jobs.worker_claim(7, 1, sys.argv[2], "sig") as granted:
    assert granted
    os._exit(42)
""", str(tmp_path), job], timeout=20, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert worker.returncode == 42
    assert jobs.read_receipt(jobs.receipt(7, 1))["state"] == "running"
    new_job, submitted = jobs.reserve(7, 1, "sig", False)
    assert submitted and new_job != job
    jobs.finish(7, 1, job, "failed")
    assert jobs.current_job(7, 1)["job_id"] == new_job


def test_finished_media_survives_worker_exit_before_receipt_commit(tmp_path, monkeypatch):
    from src.services import preview_jobs as jobs
    from src.services.local_previews import record_preview

    monkeypatch.setattr(jobs.storage_manager, "base_path", tmp_path)
    job, _ = jobs.reserve(1, 2, "sig", False)
    with jobs.worker_claim(1, 2, job, "sig") as granted:
        assert granted
        path = jobs.trial_path(1, 2, job)
        path.parent.mkdir(parents=True)
        path.write_bytes(b"approved by trial check")
        record_preview(path, "sig")
    assert jobs.current_job(1, 2)["state"] == "completed"
    with pytest.raises(jobs.PreviewConflict, match="已有试拍"):
        jobs.reserve(1, 2, "sig", True)


def test_preview_timing_uses_recording_and_frame_budget_when_relevant(tmp_path, monkeypatch):
    from src.config import settings
    from src.services.local_previews import scene_signature

    monkeypatch.setattr(media.storage_manager, "base_path", tmp_path)
    opening = media.storage_manager.get_project_path(1) / "opening.png"
    opening.write_bytes(b"first")
    scene = SimpleNamespace(project_id=1, id=3, scene_number=1, image_path=str(opening),
                            visual_description="雨", dialogue="你来了", character_name="周", image_prompt="rain",
                            project=None, shot_spec=None, audio_path=None, audio_duration=None)
    monkeypatch.setattr(settings, "GENERATION_VIDEO_PREVIEW_SECONDS", 1.5)
    shortened = scene_signature(scene)
    scene.audio_path = "voice.mp3"
    scene.audio_duration = 3.7
    spoken = scene_signature(scene)
    assert spoken != shortened
    monkeypatch.setattr(settings, "GENERATION_VIDEO_PREVIEW_SECONDS", 1.0)
    assert scene_signature(scene) == spoken
    scene.audio_duration = 4.2
    longer = scene_signature(scene)
    assert longer != spoken
    monkeypatch.setattr(settings, "GENERATION_VIDEO_MODEL_FPS", settings.GENERATION_VIDEO_MODEL_FPS + 1)
    assert scene_signature(scene) != longer


def test_previous_timing_receipts_are_retained_for_manual_review(tmp_path):
    from src.services.local_previews import preview_take_status, record_preview

    path = tmp_path / "older.mp4"
    path.write_bytes(b"old take")
    record_preview(path, "old", rejection="flash", trimmable=True)
    sidecar = path.with_suffix(".source.json")
    prior = {**json.loads(sidecar.read_text()), "signature_version": 2}
    sidecar.write_text(json.dumps(prior))
    assert preview_take_status(path, "new")[0] == "outdated"
    assert path.read_bytes() == b"old take"
    assert json.loads(sidecar.read_text()) == prior


@pytest.fixture
def two_shots(tmp_path, monkeypatch):
    monkeypatch.setattr(media.storage_manager, "base_path", tmp_path)
    script = {"scenes": [
        {"scene_number": 1, "description": "会议室", "speaker": "林", "dialogue": "不行",
         "character_description": "女产品经理", "characters": ["林"], "story_beat": "拒绝盲发"},
        {"scene_number": 2, "description": "办公室", "speaker": "周", "dialogue": "走"},
    ]}
    actor = SimpleNamespace(name="林", appearance="short hair", personality="quiet", visual_description=None)
    other = SimpleNamespace(name="周", appearance="glasses", personality="calm", visual_description=None)
    project = SimpleNamespace(script=json.dumps(script), characters=[actor, other])
    scene = SimpleNamespace(id=9, scene_number=1, project_id=1, visual_description="会议室",
                            image_prompt="current meeting", character_name="林", dialogue="不行",
                            image_path=None, project=project, shot_spec=None)
    return scene, script, media.storage_manager.get_project_path(1)


def test_unrelated_script_edits_preserve_current_frame_and_take(two_shots):
    from src.services.local_previews import trial_frame_path, scene_signature, record_preview, scene_inventory

    scene, script, root = two_shots
    opening = trial_frame_path(scene)
    opening.parent.mkdir(parents=True)
    opening.write_bytes(b"my first frame")
    signature = scene_signature(scene)
    video = root / "previews" / f"scene_9_{uuid4()}.mp4"
    video.write_bytes(b"my preview")
    record_preview(video, signature)
    script["scenes"][1]["dialogue"] = "different line"
    scene.project.script = json.dumps(script, sort_keys=True, indent=2)
    scene.project.characters[1].appearance = "changed unrelated actor"
    assert trial_frame_path(scene) == opening
    assert scene_signature(scene) == signature
    takes, inventory = scene_inventory(root, [scene], preview_catalog(root, {9: 1}))
    assert len(takes) == 1 and inventory[0]["state"] == "ready"
    scene.project.characters[0].appearance = "white hair"
    assert scene_signature(scene) != signature
    scene.project.characters[0].appearance = "short hair"
    assert scene_signature(scene) == signature
    script["scenes"][0]["story_beat"] = "发布危机"
    scene.project.script = json.dumps(script)
    assert trial_frame_path(scene) != opening
    assert opening.is_file() and video.is_file()


@pytest.mark.parametrize("change", ["description", "duplicate", "speaker", "dialogue", "number"])
def test_proposed_opening_pose_only_uses_current_unambiguous_story(two_shots, change):
    from src.services.local_previews import scene_inventory

    scene, script, root = two_shots
    shot = script["scenes"][0]
    assert "unsigned document" in scene_inventory(root, [scene], [])[1][0]["prompt"]
    if change == "duplicate":
        script["scenes"].append(dict(shot))
    elif change == "number":
        shot["scene_number"] = "1"
    else:
        shot[change] = "stale"
    scene.project.script = json.dumps(script)
    proposed = scene_inventory(root, [scene], [])[1][0]["prompt"]
    if change == "number":
        assert "unsigned document" in proposed
    else:
        assert proposed == scene.image_prompt


@pytest.mark.parametrize("reject", [False, True])
def test_version_three_receipts_are_matched_without_rewriting_the_old_files(two_shots, reject):
    from src.services.generation_review import fingerprint
    from src.services.local_previews import record_preview, scene_inventory, scene_signature, trial_frame_path

    scene, script, root = two_shots
    old_digest = fingerprint([scene.visual_description, scene.image_prompt, scene.character_name, scene.project.script])
    old = root / "previews" / "frames" / f"9-{old_digest}.png"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"legacy frame")
    assert trial_frame_path(scene) == old
    video = old.parent.parent / f"scene_9_{uuid4()}.mp4"
    video.write_bytes(b"legacy video")
    record_preview(video, scene_signature(scene, legacy_v3=True), rejection="flash" if reject else "",
                   trimmable=reject, trim_frames=(2, 22))
    sidecar = video.with_suffix(".source.json")
    prior = {**json.loads(sidecar.read_text()), "signature_version": 3}
    sidecar.write_text(json.dumps(prior))

    def status():
        return scene_inventory(root, [scene], preview_catalog(root, {9: 1}), allow_trimming=True)

    takes, rows = status()
    assert rows[0]["state"] == ("trimmable" if reject else "ready")
    assert len(takes) == 1
    if reject:
        assert takes[0]["trim_frames"] == [2, 22]
    video.write_bytes(b"replaced")
    assert status()[1][0]["state"] == "unverified"
    video.write_bytes(b"legacy video")
    scene.audio_duration = 3.7
    assert status()[1][0]["state"] == "outdated"
    assert json.loads(sidecar.read_text()) == prior
    assert old.read_bytes() == b"legacy frame"


def test_inventory_cannot_approve_a_different_version_than_it_lists(tmp_path):
    from src.services.generation_review import file_hash
    from src.services.local_previews import preview_take_status, record_preview

    path = tmp_path / "trial.mp4"
    path.write_bytes(b"listed")
    take = {"video_sha256": file_hash(path)}
    path.write_bytes(b"replacement")
    record_preview(path, "scene")
    assert preview_take_status(path, "scene", take=take)[0] == "unverified"
    assert preview_take_status(path, "scene", take={"video_sha256": file_hash(path)})[0] == "ready"
