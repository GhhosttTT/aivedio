"""Tests for the short-lived production readiness report cache."""

import pytest

from src.services import production_readiness
from src.services.production_readiness import get_cached_production_readiness


@pytest.fixture(autouse=True)
def clear_cache():
    production_readiness.clear_production_readiness_cache()
    yield
    production_readiness.clear_production_readiness_cache()


@pytest.fixture()
def build_calls(monkeypatch):
    calls = []

    def fake_build(_self, project_id, **_kwargs):
        calls.append(project_id)
        return {"status": "ready", "checks": {"project": project_id}}

    monkeypatch.setattr(
        "src.services.production_readiness.ProductionReadinessService.build_report",
        fake_build,
    )
    return calls


def test_ready_report_is_reused(build_calls):
    first = get_cached_production_readiness(None, 7, project_version="v1")
    second = get_cached_production_readiness(None, 7, project_version="v1")

    assert len(build_calls) == 1
    assert first == second


def test_cache_returns_isolated_copies(build_calls):
    first = get_cached_production_readiness(None, 7, project_version="v1")
    first["checks"]["caller"] = "mutation"

    second = get_cached_production_readiness(None, 7, project_version="v1")
    assert "caller" not in second["checks"]


def test_blocked_report_is_not_cached(build_calls, monkeypatch):
    def fake_build(_self, project_id, **_kwargs):
        build_calls.append(project_id)
        return {"status": "blocked", "blockers": [{"code": "missing"}]}

    monkeypatch.setattr(
        "src.services.production_readiness.ProductionReadinessService.build_report",
        fake_build,
    )

    get_cached_production_readiness(None, 7, project_version="v1")
    get_cached_production_readiness(None, 7, project_version="v1")

    assert len(build_calls) == 2


def test_project_version_change_invalidates_cache(build_calls):
    get_cached_production_readiness(None, 7, project_version="v1")
    get_cached_production_readiness(None, 7, project_version="v2")

    assert len(build_calls) == 2


def test_cache_expires_after_ttl(build_calls, monkeypatch):
    monkeypatch.setattr(production_readiness, "_READY_REPORT_TTL_SECONDS", 0)

    get_cached_production_readiness(None, 7, project_version="v1")
    get_cached_production_readiness(None, 7, project_version="v1")

    assert len(build_calls) == 2


def test_overrides_are_part_of_the_cache_key(build_calls):
    get_cached_production_readiness(None, 7, project_version="v1", model_override="model-a")
    get_cached_production_readiness(None, 7, project_version="v1", model_override="model-b")

    assert len(build_calls) == 2


@pytest.mark.parametrize("fail", [False, True])
def test_concurrent_requests_share_only_one_probe(monkeypatch, fail):
    from concurrent.futures import Future, ThreadPoolExecutor
    from threading import Event

    started, waiting = Event(), Event()
    calls = []

    class ObservedFuture(Future):
        def result(self, *args, **kwargs):
            waiting.set()
            return super().result(*args, **kwargs)

    def build(*args, **kwargs):
        calls.append(1)
        started.set()
        assert waiting.wait(3)
        if fail and len(calls) == 1:
            raise TimeoutError("probe")
        return {"status": "ready", "checks": {}}

    monkeypatch.setattr(production_readiness, "Future", ObservedFuture)
    monkeypatch.setattr(production_readiness.ProductionReadinessService, "build_report", build)
    with ThreadPoolExecutor(2) as pool:
        a = pool.submit(get_cached_production_readiness, None, 7)
        assert started.wait(3)
        b = pool.submit(get_cached_production_readiness, None, 7)
        if fail:
            for job in (a, b):
                with pytest.raises(TimeoutError):
                    job.result(timeout=4)
        else:
            a.result(timeout=4)["checks"]["edited"] = True
            assert not b.result(timeout=4)["checks"]
    assert len(calls) == 1
    assert get_cached_production_readiness(None, 7)["status"] == "ready"
    assert len(calls) == (2 if fail else 1)


def test_clear_during_inflight_probe_cannot_repopulate_old_result(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    started, release = Event(), Event()

    def build(*args, **kwargs):
        original = not started.is_set()
        if original:
            started.set()
            assert release.wait(3)
        return {"status": "ready", "original": original}

    monkeypatch.setattr(production_readiness.ProductionReadinessService, "build_report", build)
    with ThreadPoolExecutor(1) as pool:
        old = pool.submit(get_cached_production_readiness, None, 7)
        assert started.wait(3)
        production_readiness.clear_production_readiness_cache()
        assert not get_cached_production_readiness(None, 7)["original"]
        release.set()
        assert old.result(timeout=4)["original"]
    assert not get_cached_production_readiness(None, 7)["original"]


@pytest.mark.parametrize("status,retryable", [(429, True), (503, True), (403, False), (200, False)])
def test_probe_distinguishes_retryable_and_malformed_model_list(monkeypatch, status, retryable):
    import httpx

    def get(self, url):
        if url.endswith("/health"):
            return httpx.Response(200, request=httpx.Request("GET", url), json={"status": "ok"})
        return httpx.Response(status, request=httpx.Request("GET", url), json={"data": None})

    monkeypatch.setattr(httpx.Client, "get", get)
    blockers = []
    result = production_readiness.ProductionReadinessService(None)._probe_llama_cpp_reviewer(blockers)
    assert result.get("retryable", False) is retryable
    assert result["status"] == ("invalid_response" if status == 200 else "unavailable")
    assert blockers[0].code == "reviewer_probe_failed"
    assert ("稍后重试" in blockers[0].message) is retryable

@pytest.mark.parametrize("http_status,state,retryable", [
    (200, "loading", True), (200, "no slot available", True), (200, "error", False),
    (200, None, False), (429, None, True), (503, None, True), (404, None, False), (0, None, True),
])
def test_health_failure_never_claims_missing_model(monkeypatch, http_status, state, retryable):
    import httpx

    monkeypatch.setattr(production_readiness.settings, "LOCAL_REVIEW_BASE_URL", "http://localhost:8080/proxy/v1/")
    calls = []

    def get(self, url):
        calls.append(url)
        if not http_status:
            raise httpx.ReadTimeout("probe timed out")
        return httpx.Response(http_status, request=httpx.Request("GET", url), json={"status": state})

    monkeypatch.setattr(httpx.Client, "get", get)
    blockers = []
    result = production_readiness.ProductionReadinessService(None)._probe_llama_cpp_reviewer(blockers)
    assert calls == ["http://localhost:8080/proxy/health"]
    assert result["health"] == "unconfirmed"
    assert result["retryable"] is retryable
    assert "model_available" not in result
    assert [item.code for item in blockers] == ["reviewer_probe_failed"]
    assert ("稍后重试" in blockers[0].message) is retryable


def test_invalidation_preserves_other_projects(build_calls):
    for project in (1, 2):
        get_cached_production_readiness(None, project)
    production_readiness.clear_production_readiness_cache(1)
    for project in (1, 2):
        get_cached_production_readiness(None, project)
    assert build_calls == [1, 2, 1]
