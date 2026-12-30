from pathlib import Path
import shutil
import subprocess
from unittest.mock import Mock
import pytest
from celery.exceptions import Ignore
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from src.database.models import Base, Project, ProjectStatus, Scene, Task, TaskStatus, User
from src.tasks import audio_tasks
from src.services import dialogue_repair

@pytest.fixture
def repair_case(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///" + str(tmp_path/"repair.db"))
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    old_audio, old_srt = tmp_path/"old.mp3", tmp_path/"old.srt"
    old_audio.write_bytes(b"previous accepted audio")
    old_srt.write_bytes(b"previous accepted subtitle")
    with Session() as db:
        user = User(username="fixture", email="fixture@example.invalid", hashed_password="fixture")
        db.add(user); db.flush()
        project = Project(name="fixture", user_id=user.id, status=ProjectStatus.IN_PRODUCTION)
        db.add(project); db.flush()
        scene = Scene(project_id=project.id, scene_number=1, visual_description="fixture",
                      dialogue="Wait.", character_name="A", audio_path=str(old_audio),
                      audio_duration=2.0, subtitle_path=str(old_srt))
        task = Task(project_id=project.id, celery_task_id="repair-1", status=TaskStatus.RUNNING, total_steps=3)
        db.add_all([scene,task]); db.commit()
        ids = scene.id, project.id, task.id
    mp3 = tmp_path/"fixture.mp3"
    subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","anullsrc=r=16000:cl=mono","-t","2","-c:a","libmp3lame",str(mp3)],check=True,timeout=15)
    worker = Mock()
    def fake_speech(**kwargs):
        shutil.copyfile(mp3, kwargs["output_path"])
        return kwargs["output_path"]
    worker.generate_speech.side_effect = fake_speech
    monkeypatch.setattr(audio_tasks,"get_tts_service",lambda: worker)
    monkeypatch.setattr(audio_tasks,"draft_fallback_enabled",lambda:False)
    monkeypatch.setattr(audio_tasks,"get_db",lambda:iter([Session()]))
    monkeypatch.setattr(audio_tasks.generate_audio_task,"update_state",Mock())
    monkeypatch.setattr(audio_tasks,"get_scene_audio_path",lambda *_:str(tmp_path/"scene.wav"))
    monkeypatch.setattr(dialogue_repair,"get_scene_subtitle_path",lambda *_:str(tmp_path/"scene.srt"))
    monkeypatch.setattr(audio_tasks,"_audio_signal_metrics",lambda *_:{"audio_signal_status":"usable"})
    monkeypatch.setattr(audio_tasks,"resolve_speaker_id",lambda *_:("voiceA","fixture"))
    yield Session, ids, worker, fake_speech, old_audio, old_srt
    engine.dispose()

def run(case):
    _,(scene,project,task),*_=case
    return audio_tasks.generate_audio_task.run(scene,"Wait.","A",project,task,repair_action="refine_dialogue_audio_delivery",joint_dialogue_repair=True)

def assert_old(case):
    Session,(sid,_,_),_,_,audio,srt=case
    with Session() as db:
        scene=db.get(Scene,sid)
        assert (scene.audio_path,scene.audio_duration,scene.subtitle_path)==(str(audio),2.0,str(srt))
    assert audio.read_bytes()==b"previous accepted audio"
    assert srt.read_bytes()==b"previous accepted subtitle"

def test_repair_pair_real_file_and_sqlite_commit_duplicate_ignored(repair_case):
    result=run(repair_case)
    Session,(sid,_,_),worker,_,old_audio,old_srt=repair_case
    with Session() as db:
        scene=db.get(Scene,sid)
        assert scene.audio_path==result["audio_path"]!=str(old_audio)
        assert scene.subtitle_path!=str(old_srt) and Path(scene.subtitle_path).is_file()
        assert Path(scene.audio_path).is_file()
        assert len(Path(scene.subtitle_path).read_text(encoding="utf-8"))>0
    assert old_audio.read_bytes()==b"previous accepted audio" and old_srt.read_bytes()==b"previous accepted subtitle"
    with pytest.raises(Ignore,match="already published"):
        run(repair_case)
    worker.generate_speech.assert_called_once()

@pytest.mark.parametrize("change",["cancel","newer","dialogue"])
def test_repair_late_candidate_does_not_replace_current(repair_case,change):
    Session,(sid,pid,tid),worker,original,*_=repair_case
    def late(**kwargs):
        result=original(**kwargs)
        with Session() as db:
            if change=="cancel": db.get(Task,tid).status=TaskStatus.CANCELLED
            elif change=="newer": db.add(Task(project_id=pid,celery_task_id="repair-2",status=TaskStatus.RUNNING,total_steps=3))
            else: db.get(Scene,sid).dialogue="Leave."
            db.commit()
        return result
    worker.generate_speech.side_effect=late
    with pytest.raises(ValueError if change == 'dialogue' else Ignore): run(repair_case)
    assert_old(repair_case)

def test_repair_subtitle_failure_keeps_original(repair_case, monkeypatch):
    monkeypatch.setattr(audio_tasks,"prepare_repair_subtitle",Mock(side_effect=ValueError("subtitle failed")))
    with pytest.raises(ValueError,match="subtitle failed"): run(repair_case)
    assert_old(repair_case)

def test_repair_cancelled_before_synthesis(repair_case):
    Session,(_,_,tid),worker,*_=repair_case
    with Session() as db:
        db.get(Task,tid).status=TaskStatus.CANCELLED;db.commit()
    with pytest.raises(Ignore):run(repair_case)
    worker.generate_speech.assert_not_called()
    assert_old(repair_case)


def test_repair_commit_failure_keeps_previous_pair(repair_case, monkeypatch):
    Session,*_=repair_case
    def failure_session():
        db=Session()
        monkeypatch.setattr(db,"commit",Mock(side_effect=RuntimeError("commit failed")))
        return iter([db])
    monkeypatch.setattr(audio_tasks,"get_db",failure_session)
    with pytest.raises(RuntimeError,match="commit failed"):run(repair_case)
    assert_old(repair_case)


def test_repair_cancel_after_both_candidates_keeps_previous_pair(repair_case, monkeypatch):
    Session,(_,_,tid),*_=repair_case
    original=audio_tasks.prepare_repair_subtitle
    def cancel_after(*args):
        result=original(*args)
        with Session() as db:
            db.get(Task,tid).status=TaskStatus.CANCELLED;db.commit()
        return result
    monkeypatch.setattr(audio_tasks,"prepare_repair_subtitle",cancel_after)
    with pytest.raises(Ignore):run(repair_case)
    assert_old(repair_case)


def test_repair_retry_new_task_after_failure(repair_case, monkeypatch):
    Session,(sid,pid,tid),worker,original,*tail=repair_case
    worker.generate_speech.side_effect=RuntimeError("no provider")
    with pytest.raises(RuntimeError,match="no provider"):run(repair_case)
    assert_old(repair_case)
    with Session() as db:
        db.get(Task,tid).status=TaskStatus.FAILED
        retry=Task(project_id=pid,celery_task_id="retry",status=TaskStatus.RUNNING,total_steps=3)
        db.add(retry);db.commit();new_id=retry.id
    worker.generate_speech.side_effect=original
    result=run((Session,(sid,pid,new_id),worker,original,*tail))
    with Session() as db:
        assert db.get(Scene,sid).audio_path==result["audio_path"]


def test_repair_voice_change_after_generation_keeps_previous_pair(repair_case, monkeypatch):
    monkeypatch.setattr(audio_tasks,"resolve_speaker_id",Mock(side_effect=[("voiceA","fixture"),("voiceB","fixture")]))
    with pytest.raises(ValueError,match="voice binding changed"):run(repair_case)
    assert_old(repair_case)


def test_legacy_pending_repair_is_not_mixed_with_new_publish_contract(repair_case):
    _,(scene,project,task),worker,*_=repair_case
    with pytest.raises(ValueError,match="Legacy dialogue repair"):
        audio_tasks.generate_audio_task.run(scene,"Wait.","A",project,task,repair_action="refine_dialogue_audio_delivery")
    worker.generate_speech.assert_not_called()
    assert_old(repair_case)


def test_joint_repair_counts_one_real_success_callback(repair_case, monkeypatch):
    from src.database import session as db_session
    from src.tasks import celery_app as celery_module
    Session,(sid,pid,tid),*_=repair_case
    monkeypatch.setattr(db_session,"get_db_session",lambda:iter([Session()]))
    monkeypatch.setattr(celery_module,"_broadcast_task_event",Mock())
    result=run(repair_case)
    args=(sid,"Wait.","A",pid,tid)
    kwargs={"repair_action":"refine_dialogue_audio_delivery","joint_dialogue_repair":True}
    audio_tasks.generate_audio_task.on_success(result,"step-repair",args,kwargs)
    with Session() as db:
        task=db.get(Task,tid)
        assert task.current_step==1
        assert task.progress==pytest.approx(100/3)
        assert task.status==TaskStatus.RUNNING
    with pytest.raises(Ignore):run(repair_case)
    with Session() as db:
        assert db.get(Task,tid).current_step==1


def test_repair_stale_request_text_fails_before_provider(repair_case):
    _,(scene,project,task),worker,*_=repair_case
    with pytest.raises(ValueError,match="inputs changed"):
        audio_tasks.generate_audio_task.run(scene,"Old line.","A",project,task,repair_action="refine_dialogue_audio_delivery",joint_dialogue_repair=True)
    worker.generate_speech.assert_not_called()
    assert_old(repair_case)


def test_official_receipt_bound_to_real_repair_candidate(repair_case,monkeypatch):
    import base64,json
    from src.services import mimo_tts
    from src.utils.media_quality_paths import audio_quality_report_path
    Session,(sid,pid,tid),worker,_,old_audio,*_=repair_case
    cue="压低嗓音，停顿后强调门"
    with Session() as db:
        db.get(Project,pid).script=json.dumps({"scenes":[{"scene_number":1,"shot_spec":{
            "character_states":[{"character_name":"A","emotion":cue},{"character_name":"B","emotion":"大声笑"}]}}]})
        db.commit()
    data=(old_audio.parent/"fixture.mp3").read_bytes()
    client=Mock()
    client.post.return_value.status_code=200
    client.post.return_value.json.return_value={"id":"req-fixture","model":mimo_tts.MODEL,"choices":[
        {"finish_reason":"stop","message":{"audio":{"id":"audio-fixture","data":base64.b64encode(data).decode()}}}]}
    worker.protocol=mimo_tts.PROTOCOL
    worker.generate_speech.side_effect=lambda **kwargs:mimo_tts.synthesize(client,**kwargs)
    monkeypatch.setattr(audio_tasks,"resolve_speaker_id",lambda *_:("Mia","fixture"))
    result=run(repair_case)
    receipt=json.loads(audio_quality_report_path(result["audio_path"]).read_text(encoding="utf-8"))["audio_profile"]["provider_receipt"]
    assert receipt["request_id"]=="req-fixture" and receipt["voice_id"]=="Mia"
    assert receipt["status"]=="response_received" and receipt["director_cue"]==cue
    body=client.post.call_args.kwargs["json"]
    assert cue in body["messages"][0]["content"] and "大声笑" not in body["messages"][0]["content"]
    assert body["messages"][1]["content"]=="Wait."
    client.post.assert_called_once()


def test_unattested_official_candidate_keeps_previous_pair(repair_case,monkeypatch):
    from src.services import mimo_tts
    _,_,worker,original,*_=repair_case
    worker.protocol=mimo_tts.PROTOCOL
    def unattested(**kwargs):
        kwargs.pop("director_cue",None)
        return original(**kwargs)
    worker.generate_speech.side_effect=unattested
    monkeypatch.setattr(audio_tasks,"resolve_speaker_id",lambda *_:("Mia","fixture"))
    with pytest.raises(FileNotFoundError):run(repair_case)
    assert_old(repair_case)


def normal_audio(case, text="Wait.", speaker="A", **kwargs):
    _, (sid, pid, tid), *_ = case
    return audio_tasks.generate_audio_task.run(sid, text, speaker, pid, tid, **kwargs)


@pytest.mark.parametrize("change", ["cancel", "supersede", "wrong_line", "wrong_speaker", "empty_line"])
def test_normal_audio_skips_obsolete_requests_before_tts(repair_case, change):
    Session, (_, pid, tid), worker, *_ = repair_case
    with Session() as db:
        if change == "cancel":
            db.get(Task, tid).status = TaskStatus.CANCELLED
        if change == "supersede":
            db.add(Task(project_id=pid, celery_task_id="later", total_steps=1))
        db.commit()
    with pytest.raises(Ignore if change in {"cancel", "supersede"} else ValueError):
        normal_audio(repair_case, text={"wrong_line": "Go.", "empty_line": ""}.get(change, "Wait."),
                     speaker="B" if change == "wrong_speaker" else "A")
    worker.generate_speech.assert_not_called()
    assert_old(repair_case)


@pytest.mark.parametrize("change", ["cancel", "supersede", "text", "speaker", "emotion", "new_audio", "new_subtitle"])
def test_normal_audio_late_result_preserves_current_take(repair_case, change):
    import json

    Session, (sid, pid, tid), worker, original, old_audio, old_srt = repair_case

    def late(**kwargs):
        result = original(**kwargs)
        with Session() as db:
            scene = db.get(Scene, sid)
            if change == "cancel":
                db.get(Task, tid).status = TaskStatus.CANCELLED
            elif change == "supersede":
                db.add(Task(project_id=pid, celery_task_id="later", total_steps=1))
            elif change == "text":
                scene.dialogue = "Go."
            elif change == "speaker":
                scene.character_name = "B"
            elif change == "emotion":
                db.get(Project, pid).script = json.dumps({"scenes": [{"scene_number": 1, "shot_spec": {
                    "character_states": [{"character_name": "A", "emotion": "sad"}]}}]})
            elif change == "new_audio":
                scene.audio_path = "newer.mp3"
            else:
                scene.subtitle_path = "newer.srt"
            db.commit()
        return result

    worker.generate_speech.side_effect = late
    with pytest.raises(Ignore if change in {"cancel", "supersede"} else ValueError):
        normal_audio(repair_case)
    with Session() as db:
        current = db.get(Scene, sid)
        assert current.audio_path == ("newer.mp3" if change == "new_audio" else str(old_audio))
        assert current.subtitle_path == ("newer.srt" if change == "new_subtitle" else str(old_srt))
    assert old_audio.read_bytes() == b"previous accepted audio"
    assert old_srt.read_bytes() == b"previous accepted subtitle"


@pytest.mark.parametrize("change", ["bad_signal", "actor", "voice", "unexpected", "audio", "report", "commit"])
def test_normal_audio_requires_inspected_recording_and_current_identity(repair_case, monkeypatch, change):
    from src.database.models import Character

    Session, (_, pid, _), worker, _, old_audio, _ = repair_case
    if change == "bad_signal":
        monkeypatch.setattr(audio_tasks, "_audio_signal_metrics", lambda *_: {"audio_signal_status": "near_silent"})
    elif change == "actor":
        with Session() as db:
            db.add_all([Character(project_id=pid, name="A"), Character(project_id=pid, name="A")])
            db.commit()
    elif change == "voice":
        monkeypatch.setattr(audio_tasks, "resolve_speaker_id", Mock(side_effect=[("A", "test"), ("B", "test")]))
    elif change == "unexpected":
        worker.generate_speech.side_effect = lambda **kwargs: str(old_audio)
    elif change == "commit":
        db = Session()
        monkeypatch.setattr(db, "commit", Mock(side_effect=RuntimeError("commit failed")))
        monkeypatch.setattr(audio_tasks, "get_db", lambda: iter([db]))
    else:
        original = audio_tasks.write_report

        def replace(path, report):
            original(path, report)
            target = path if change == "report" else Path(report["audio_path"])
            target.write_bytes(b"{}")

        monkeypatch.setattr(audio_tasks, "write_report", replace)
    with pytest.raises(RuntimeError if change == "commit" else ValueError):
        normal_audio(repair_case)
    if change == "actor":
        worker.generate_speech.assert_not_called()
    assert_old(repair_case)
    assert not list(old_audio.parent.glob("scene_*"))


def test_normal_audio_detaches_both_files_only_after_confirmed_silence(repair_case):
    Session, (sid, _, _), worker, _, old_audio, old_srt = repair_case
    with Session() as db:
        db.get(Scene, sid).dialogue = "无对白"
        db.commit()
    assert normal_audio(repair_case, "无对白")["status"] == "skipped"
    worker.generate_speech.assert_not_called()
    with Session() as db:
        scene = db.get(Scene, sid)
        assert (scene.audio_path, scene.audio_duration, scene.subtitle_path) == (None, 0, None)
    assert old_audio.is_file() and old_srt.is_file()


def test_lost_repair_reports_cannot_turn_a_repair_into_a_native_take(repair_case):
    from src.services.dialogue_repair import repaired_dialogue_selected, subtitle_repair_origin
    from src.services.generation_review import file_hash
    from src.utils.media_quality_paths import audio_quality_report_path, subtitle_quality_report_path

    run(repair_case)
    Session, (sid, _, _), *_ = repair_case
    with Session() as db:
        scene = db.get(Scene, sid)
        assert repaired_dialogue_selected(scene)
        audio_quality_report_path(scene.audio_path).unlink()
        subtitle_quality_report_path(scene.subtitle_path).unlink()
        for subtitle in (scene.subtitle_path, None):
            scene.subtitle_path = subtitle
            with pytest.raises(ValueError, match="repair"):
                repaired_dialogue_selected(scene)
            with pytest.raises(ValueError, match="repair"):
                subtitle_repair_origin(scene, file_hash(Path(scene.audio_path)))
