import base64
import json
from unittest.mock import Mock
import httpx
import pytest
from src.services.tts_service import TTSService, TTSError, TTSQuotaError, resolve_speaker_id
from src.services import mimo_tts

def service_with_handler(monkeypatch, handler):
    monkeypatch.delenv("TTS_BASE_URL", raising=False)
    real_client=httpx.Client
    monkeypatch.setattr(httpx,"Client",lambda **kwargs:real_client(transport=httpx.MockTransport(handler),**kwargs))
    service=TTSService(api_key="fixture-not-real", protocol="mimo_v25")
    headers=service.client.headers
    assert headers.get("api-key")=="fixture-not-real" and "authorization" not in headers
    return service

def response(data=b"fixture bytes", finish="stop", model=mimo_tts.MODEL):
    return httpx.Response(200,json={"id":"request-1","model":model,"choices":[
        {"finish_reason":finish,"message":{"audio":{"id":"audio-1","data":base64.b64encode(data).decode()}}}]})

def test_exact_official_contract_and_two_lines_same_voice(tmp_path,monkeypatch):
    requests=[]
    def handler(request):
        requests.append(request)
        return response()
    service=service_with_handler(monkeypatch,handler)
    for index,(line,emotion,speed) in enumerate([("别开门。","fearful",0.85),("是你吗？快进来！","happy",1.1)]):
        path=tmp_path/f"line{index}.mp3"
        assert service.generate_speech(line,"冰糖",emotion,speed,str(path))==str(path)
        receipt=mimo_tts.verify_receipt(path,line,"冰糖",emotion,speed)
        assert receipt["status"]=="response_received" and receipt["provider_audio_id"]=="audio-1"
        body=json.loads(requests[-1].content)
        assert str(requests[-1].url)==mimo_tts.ENDPOINT
        assert body["model"]==mimo_tts.MODEL and body["stream"] is False
        assert body["audio"]=={"format":"mp3","voice":"冰糖"}
        assert body["messages"][1]=={"role":"assistant","content":line}
        assert body["messages"][0]["role"]=="user" and line not in body["messages"][0]["content"]
        assert "emotion" not in body and "speed" not in body
        assert "fixture-not-real" not in json.dumps(receipt)
    assert len(requests)==2
    assert json.loads(requests[0].content)["messages"][0]!=json.loads(requests[1].content)["messages"][0]

@pytest.mark.parametrize("kind",["http","quota","timeout","truncated","bad_model","empty","bad_base64"])
def test_official_failures_never_repeat_or_create_file(tmp_path,monkeypatch,kind):
    calls=[]
    def handler(request):
        calls.append(request)
        if kind=="http": return httpx.Response(500)
        if kind=="quota": return httpx.Response(429)
        if kind=="timeout": raise httpx.ReadTimeout("fixture error",request=request)
        if kind=="truncated": return response(finish="length")
        if kind=="bad_model": return response(model="different")
        if kind=="empty": return response(data=b"")
        return httpx.Response(200,json={"id":"req","model":mimo_tts.MODEL,"choices":[
            {"finish_reason":"stop","message":{"audio":{"id":"audio","data":"!!!"}}}]})
    service=service_with_handler(monkeypatch,handler)
    path=tmp_path/"new.mp3"
    with pytest.raises(TTSQuotaError if kind=="quota" else TTSError):
        service.generate_speech("Hello","Mia","neutral",1.0,str(path))
    assert len(calls)==1 and not path.exists() and not mimo_tts.receipt_path(path).exists()

def test_unknown_voice_and_non_versioned_output_do_not_submit(tmp_path,monkeypatch):
    handler=Mock()
    service=service_with_handler(monkeypatch,handler)
    with pytest.raises(ValueError,match="voice ID"):
        service.generate_speech("Hello","unknown actor","neutral",1.0,str(tmp_path/"new.mp3"))
    path=tmp_path/"existing.mp3"
    path.write_bytes(b"old")
    with pytest.raises(ValueError,match="new MP3"):
        service.generate_speech("Hello","Mia","neutral",1.0,str(path))
    assert path.read_bytes()==b"old"
    handler.assert_not_called()

def test_official_never_uses_legacy_endpoint_and_legacy_default_unchanged(monkeypatch):
    monkeypatch.delenv("TTS_PROTOCOL",raising=False)
    monkeypatch.delenv("TTS_BASE_URL",raising=False)
    with pytest.raises(ValueError,match="official HTTPS endpoint"):
        TTSService(api_key="fixture",protocol="mimo_v25",base_url="https://legacy.invalid/generate")
    legacy=TTSService(api_key="fixture")
    assert legacy.protocol=="legacy" and legacy.base_url=="https://mimo.xiaomi.com/api/v2/tts"
    legacy.close()
    monkeypatch.setenv("TTS_PROTOCOL","mimo_v25")
    monkeypatch.setenv("TTS_SPEAKER_MAP_JSON",'{"Hero":"Mia"}')
    assert resolve_speaker_id("Hero")==("Mia","configured_character_voice_map")
    monkeypatch.delenv("TTS_DEFAULT_SPEAKER",raising=False)
    assert resolve_speaker_id("default")[0]=="mimo_default"

def test_receipt_rejects_tampered_audio_or_wrong_requested_line(tmp_path,monkeypatch):
    service=service_with_handler(monkeypatch,lambda request:response())
    path=tmp_path/"new.mp3"
    service.generate_speech("Hello","Mia","neutral",1.0,str(path))
    with pytest.raises(ValueError,match="receipt"):
        mimo_tts.verify_receipt(path,"Other","Mia","neutral",1.0)
    path.write_bytes(b"tampered")
    with pytest.raises(ValueError,match="receipt"):
        mimo_tts.verify_receipt(path,"Hello","Mia","neutral",1.0)


def test_explicit_actor_direction_is_not_spoken_text(tmp_path, monkeypatch):
    calls=[]
    def handler(request):
        calls.append(json.loads(request.content))
        return response()
    service=service_with_handler(monkeypatch,handler)
    path=tmp_path/"intent.mp3"
    cue="压低嗓音，停顿后强调门"
    service.generate_speech("别开门。","Mia","fearful",0.9,str(path),director_cue=cue)
    assert cue in calls[0]["messages"][0]["content"]
    assert calls[0]["messages"][1]["content"]=="别开门。"
    assert mimo_tts.verify_receipt(path,"别开门。","Mia","fearful",0.9,cue)["director_cue"]==cue
