import io
import json
import zipfile
import shutil

import pytest

from src.api.dependencies import get_current_user
from src.database.models import Character, Project, Scene, User
from src.services.video_director_service import VideoDirectorService
from src.tasks import image_tasks
from src.tasks.video_tasks import _current_scene_story_contract, preview_scene_video_task
from src.utils.storage import storage_manager


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js")
def test_project_to_reaction_shot(client, db_session, monkeypatch, tmp_path):
    user = User(username="director", email="director@example.com", hashed_password="x")
    db_session.add(user)
    db_session.commit()
    monkeypatch.setitem(client.app.dependency_overrides, get_current_user, lambda: user)
    created = client.post("/api/projects", json={"name": "屋顶对峙", "theme": "悬疑"})
    assert created.status_code == 201, created.text
    pid = created.json()["id"]
    url = f"/api/projects/{pid}"
    project = db_session.get(Project, pid)
    # Seed a legacy script in place of an LLM. All edits go through HTTP.
    names = ["林", "周"]
    items = [
        dict(scene_number=1, description="林周对视", characters=names, environment="雨夜屋顶",
             location_id="L01", blocking="林：画左，右45度；周：画右，侧脸"),
        dict(scene_number=2, description="林回头", characters=["林"], environment="栏杆",
             location_id="L01", blocking="林：画左，正面"),
    ]
    project.script = json.dumps(dict(characters=[dict(name=n) for n in names], scenes=items))
    db_session.add_all(Character(project_id=pid, name=n) for n in names)
    db_session.add_all(Scene(project_id=pid, scene_number=s["scene_number"],
                             visual_description=s["description"]) for s in items)
    db_session.commit()
    compiled = client.post(url + "/compile-shot-contracts")
    assert compiled.status_code == 200, compiled.text

    def read_script():
        response = client.get(url)
        assert response.status_code == 200, response.text
        return json.loads(response.json()["script"])

    plan = read_script()["storyboard_audit"]["production"]
    assert plan["bindings"][1]["start_seconds"] == plan["bindings"][0]["seconds"]
    db_session.expire_all()
    shots = db_session.query(Scene).filter_by(project_id=pid).order_by(Scene.scene_number).all()
    views = {}
    monkeypatch.setattr(image_tasks, "_turnaround_control_for_character",
                        lambda actor, pid, view: views.update({actor.name: view}))
    image_tasks._visible_character_payload(shots[0], pid, db_session)
    assert views == {"林": "three_quarter_right", "周": "side"}
    preview_plan = VideoDirectorService().plan_scene(
        shots[0], visible_characters=[{"name": "周"}, {"name": "林"}])
    assert preview_plan.spatial_plan["character_positions"]["周"] == "frame right"
    assert preview_plan.spatial_plan["screen_coordinates"]["林"]["x"] == .22
    edit = dict(visual_description="林回头", characters=["林"], character_name="周", dialogue="停")
    saved = client.put(url + "/scenes/2", json=edit)
    assert saved.status_code == 200, saved.text
    script = read_script()
    item = script["scenes"][1]
    assert item["characters"] == ["林"] and item["speaker"] == "周"
    packed = client.get(url + "/storyboard-pack")
    assert packed.status_code == 200
    with zipfile.ZipFile(io.BytesIO(packed.content)) as archive:
        delivery = json.loads(archive.read("manifest.json"))
        assert delivery["missing"] > 0
        assert "画外音" in archive.read(delivery["manifest"][1]["prompt"]).decode()
    assert script["storyboard_audit"]["production"]["bindings"][1]["location"] == "雨夜屋顶"
    db_session.expire_all()
    cast = image_tasks._visible_character_payload(shots[1], pid, db_session)
    assert [c["name"] for c in cast] == ["林"]
    story = _current_scene_story_contract(shots[1], pid, db_session)
    video = VideoDirectorService().plan_scene(shots[1], visible_characters=cast, story_contract=story)
    assert "Offscreen dialogue" in video.director_prompt
    assert "雨夜屋顶" in video.director_prompt
    assert client.put(url + "/scenes/2", json={**edit, "characters": ["未知"]}).status_code == 422
    assert read_script() == script

    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    opening = tmp_path / "projects" / str(pid) / "frame.png"
    opening.parent.mkdir(parents=True)
    from PIL import Image
    Image.new("RGB", (32, 48)).save(opening)
    shots[1].image_path = str(opening)
    db_session.commit()
    jobs = []
    monkeypatch.setattr(preview_scene_video_task, "apply_async", lambda **job: jobs.append(job))
    preview = url + "/scenes/2/local-preview"
    queued = client.post(preview)
    assert queued.status_code == 202, queued.text
    assert len(jobs) == 1 and jobs[0]["queue"] == "video"
    empty = client.put(url + "/scenes/2", json={**edit, "visual_description": "雨落屋顶",
                                             "characters": [], "shot_spec": None})
    assert empty.status_code == 200, empty.text
    silent = read_script()["storyboard_audit"]["production"]["bindings"][1]
    assert silent["people"] == [] and silent["speaker"] == "周"
    db_session.expire_all()
    assert not image_tasks._visible_character_payload(shots[1], pid, db_session)
    insert = VideoDirectorService().plan_scene(
        shots[1], story_contract=_current_scene_story_contract(shots[1], pid, db_session))
    assert "Empty insert" in insert.director_prompt
    stale = client.get(preview, params={"preview_token": queued.json()["preview_token"]})
    assert stale.status_code == 200, stale.text
    assert stale.json()["status"] == "failed" and "过期" in stale.json()["error"]
    assert len(jobs) == 1


@pytest.mark.parametrize("numbers", [["1"], [1, "1"], [True], [1.0]])
def test_scene_edit_resolves_string_numbers_without_appending_another_shot(client, db_session, monkeypatch, numbers):
    user = User(username="editor", email="editor@example.com", hashed_password="x")
    db_session.add(user)
    db_session.commit()
    monkeypatch.setitem(client.app.dependency_overrides, get_current_user, lambda: user)
    created = client.post("/api/projects", json={"name": "导入旧脚本", "theme": "悬疑"})
    pid = created.json()["id"]
    project = db_session.get(Project, pid)
    original = json.dumps({"scenes": [
        {"scene_number": number, "description": "旧镜头", "visual_description": "旧镜头", "characters": []}
        for number in numbers
    ]})
    project.script = original
    scene = Scene(project_id=pid, scene_number=1, visual_description="旧镜头", image_path="keep.png")
    db_session.add(scene)
    db_session.commit()
    response = client.put(f"/api/projects/{pid}/scenes/1", json={"visual_description": "新镜头", "characters": []})
    db_session.expire_all()
    if numbers == ["1"]:
        assert response.status_code == 200, response.text
        item, = json.loads(project.script)["scenes"]
        assert type(item["scene_number"]) is int
        assert item["description"] == item["visual_description"] == scene.visual_description == "新镜头"
    else:
        assert response.status_code == 409
        assert project.script == original and scene.image_path == "keep.png"
