"""
API 速率限制测试

测试速率限制中间件的功能
"""
import pytest
from unittest.mock import Mock, patch, MagicMock
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from src.api.rate_limiter import (
    parse_rate_limit,
    RateLimiter,
    RateLimitMiddleware,
    RateLimitExceeded,
    get_redis_client
)


class TestRateLimiter:
    """测试 RateLimiter 类"""
    
    def test_init(self):
        """测试初始化"""
        limiter = RateLimiter(rate=10, period=60)
        assert limiter.rate == 10
        assert limiter.period == 60
        assert limiter.redis_client is None
        assert limiter._local_storage == {}
    
    def test_get_key(self):
        """测试生成 Redis 键"""
        limiter = RateLimiter()
        key = limiter._get_key("user:123")
        assert key == "rate_limit:user:123"
    
    def test_check_rate_limit_local_allow(self):
        """测试本地速率限制 - 允许请求"""
        limiter = RateLimiter(rate=5, period=60)
        
        # 前 5 个请求应该被允许
        for i in range(5):
            allowed, retry_after = limiter._check_rate_limit_local("test_user")
            assert allowed is True
            assert retry_after == 0
    
    def test_check_rate_limit_local_deny(self):
        """测试本地速率限制 - 拒绝请求"""
        limiter = RateLimiter(rate=5, period=60)
        
        # 前 5 个请求被允许
        for i in range(5):
            limiter._check_rate_limit_local("test_user")
        
        # 第 6 个请求应该被拒绝
        allowed, retry_after = limiter._check_rate_limit_local("test_user")
        assert allowed is False
        assert retry_after > 0
    
    def test_check_rate_limit_local_cleanup(self):
        """测试本地速率限制 - 清理过期记录"""
        limiter = RateLimiter(rate=5, period=1)  # 1 秒窗口
        
        # 添加 5 个请求
        for i in range(5):
            limiter._check_rate_limit_local("test_user")
        
        # 等待 1.5 秒，记录应该过期
        import time
        time.sleep(1.5)
        
        # 新请求应该被允许
        allowed, retry_after = limiter._check_rate_limit_local("test_user")
        assert allowed is True
    
    def test_local_storage_prunes_stale_identifiers(self):
        """长期运行时清理过期/空的 IP key，避免内存无限增长"""
        import time

        limiter = RateLimiter(rate=5, period=10)
        limiter.cleanup_interval = 0
        now = time.time()
        limiter._local_storage = {
            "ip:stale": [now - 60],
            "ip:active": [now - 1],
            "ip:empty": [],
        }

        limiter._check_rate_limit_local("ip:new")

        assert "ip:stale" not in limiter._local_storage
        assert "ip:empty" not in limiter._local_storage
        assert "ip:active" in limiter._local_storage
        assert "ip:new" in limiter._local_storage

    def test_check_rate_limit_redis_fallback(self):
        """测试 Redis 速率限制 - 回退到本地"""
        # 创建一个会抛出异常的 Mock Redis 客户端
        mock_redis = Mock()
        mock_redis.pipeline.side_effect = Exception("Redis error")
        
        limiter = RateLimiter(rate=5, period=60, redis_client=mock_redis)
        
        # 应该回退到本地限流
        allowed, retry_after = limiter._check_rate_limit_redis("test_user")
        assert allowed is True

    def test_check_rate_limit_redis_uses_unique_members(self):
        class Pipeline:
            def __init__(self):
                self.zadd_calls = []

            def zremrangebyscore(self, *args):
                return self

            def zcard(self, *args):
                return self

            def zadd(self, key, members):
                self.zadd_calls.append((key, members))
                return self

            def expire(self, *args):
                return self

            def execute(self):
                return [0, 0, 1, 1]

        pipeline = Pipeline()
        redis_client = Mock()
        redis_client.pipeline.return_value = pipeline
        limiter = RateLimiter(rate=5, period=60, redis_client=redis_client)

        assert limiter._check_rate_limit_redis("test_user") == (True, 0)
        assert limiter._check_rate_limit_redis("test_user") == (True, 0)

        first_member = next(iter(pipeline.zadd_calls[0][1]))
        second_member = next(iter(pipeline.zadd_calls[1][1]))
        assert first_member != second_member
    
    def test_get_redis_client_success(self):
        """测试获取 Redis 客户端 - 成功"""
        module = Mock()
        with patch.dict("sys.modules", {"redis": module}), patch("src.api.rate_limiter.settings") as config:
            config.REDIS_URL = "redis://localhost:6379/0"
            assert get_redis_client() is module.from_url.return_value
            module.from_url.return_value.ping.assert_called_once_with()

    def test_get_redis_client_no_url(self):
        """测试获取 Redis 客户端 - 未配置 URL"""
        with patch('src.api.rate_limiter.settings') as mock_settings:
            mock_settings.REDIS_URL = None
            
            client = get_redis_client()
            assert client is None
    
    def test_get_redis_client_import_error(self):
        """测试获取 Redis 客户端 - 导入失败"""
        with patch.dict("sys.modules", {"redis": None}):
            assert get_redis_client() is None


class TestRateLimitMiddleware:
    """测试 RateLimitMiddleware 类"""
    
    def test_init(self):
        """测试初始化"""
        app = FastAPI()
        middleware = RateLimitMiddleware(
            app,
            default_rate=60,
            default_period=60
        )
        
        assert middleware.default_limiter.rate == 60
        assert middleware.default_limiter.period == 60
        assert "/api/auth/login" in middleware.path_limiters
        assert "/api/auth/register" in middleware.path_limiters
        assert "/api/projects" in middleware.path_limiters
    
    def test_get_identifier_with_user(self):
        """测试获取标识符 - 使用用户 ID"""
        app = FastAPI()
        middleware = RateLimitMiddleware(app)
        
        # Mock 请求对象
        request = Mock(spec=Request)
        request.state = Mock()
        request.state.user = Mock()
        request.state.user.id = 123
        
        identifier = middleware._get_identifier(request)
        assert identifier == "user:123"
    
    def test_get_identifier_with_ip(self):
        """测试获取标识符 - 使用 IP 地址"""
        app = FastAPI()
        middleware = RateLimitMiddleware(app)
        
        # Mock 请求对象（无用户）
        request = Mock(spec=Request)
        request.state = Mock()
        request.state.user = None
        request.client = Mock()
        request.client.host = "192.168.1.1"
        request.headers = {}
        
        identifier = middleware._get_identifier(request)
        assert identifier == "ip:192.168.1.1"
    
    def test_get_identifier_with_forwarded_ip(self, monkeypatch):
        """测试获取标识符 - 信任代理时使用 X-Forwarded-For"""
        monkeypatch.setattr("src.api.rate_limiter.settings.TRUST_X_FORWARDED_FOR", True)
        app = FastAPI()
        middleware = RateLimitMiddleware(app)
        
        # Mock 请求对象（无用户，有 X-Forwarded-For）
        request = Mock(spec=Request)
        request.state = Mock()
        request.state.user = None
        request.client = Mock()
        request.client.host = "192.168.1.1"
        request.headers = {"X-Forwarded-For": "10.0.0.1, 192.168.1.1"}
        
        identifier = middleware._get_identifier(request)
        assert identifier == "ip:10.0.0.1"

    def test_get_identifier_ignores_forwarded_ip_by_default(self, monkeypatch):
        """直连部署下不能信任可伪造的 X-Forwarded-For，否则可绕过登录限流"""
        monkeypatch.setattr("src.api.rate_limiter.settings.TRUST_X_FORWARDED_FOR", False)
        app = FastAPI()
        middleware = RateLimitMiddleware(app)
        request = Mock(spec=Request)
        request.state = Mock()
        request.state.user = None
        request.client = Mock()
        request.client.host = "192.168.1.1"
        request.headers = {"X-Forwarded-For": "10.0.0.1"}

        identifier = middleware._get_identifier(request)

        assert identifier == "ip:192.168.1.1"
    
    def test_get_limiter_exact_match(self):
        """测试获取限制器 - 精确匹配"""
        app = FastAPI()
        middleware = RateLimitMiddleware(app)
        
        limiter = middleware._get_limiter("/api/auth/login")
        assert limiter.rate == 5
        assert limiter.period == 60
    
    def test_redis_buckets_follow_policies_not_individual_urls(self):
        middleware = RateLimitMiddleware(FastAPI(), redis_client=Mock())
        def key(path, method="GET"):
            return middleware._get_limiter(path, method)._get_key("ip:127.0.0.1")

        poll = "/api/projects/6/scenes/1/local-preview"
        assert len({key("/api/auth/login", "POST"), key("/api/auth/register", "POST"),
                    key("/api/projects"), key("/api/auth/me"), key(poll)}) == 5
        assert key(poll) == key("/api/projects/7/scenes/3/local-preview")
        assert key(poll, "POST") == key("/api/projects")

    def test_workspace_media_and_polling_do_not_starve_production(self):
        middleware = RateLimitMiddleware(FastAPI())
        key = "ip:127.0.0.1"
        limiter = middleware._get_limiter
        media = limiter("/api/projects/6/media-url")
        assert media is limiter("/api/projects/8/media-url/")
        for _ in range(6):
            for path in ("", "/topic-brief", "/topic-brief/market-signals", "/generation-review",
                         "/local-previews", "/production-task", "/production-readiness"):
                assert limiter("/api/projects/6" + path).check(key)[0]
            for _ in range(15):
                assert media.check(key)[0]
                assert limiter("/api/media").check(key)[0]
        assert limiter("/api/projects/6/produce", "POST").check(key)[0]
        assert limiter("/api/projects/6/media-url", "POST") is limiter("/api/projects")
        readiness = limiter("/api/projects/6/production-readiness")
        assert readiness is limiter("/api/projects/video-engine/preflight")
        assert readiness is limiter("/api/projects/8/production-readiness/")
        assert readiness is not limiter("/api/projects")
        for _ in range(readiness.rate - 6):
            assert readiness.check(key)[0]
        allowed, retry = readiness.check(key)
        assert not allowed and 1 <= retry <= readiness.period
        assert limiter("/api/projects/6/produce", "POST").check(key)[0]
        assert limiter("/api/projects/6/production-readiness", "POST") is limiter("/api/projects")
        for _ in range(media.rate - 90):
            assert media.check(key)[0]
        assert not media.check(key)[0]
        assert limiter("/api/auth/login", "POST").rate == 5

    def test_get_limiter_default(self):
        """测试获取限制器 - 使用默认"""
        app = FastAPI()
        middleware = RateLimitMiddleware(app)
        
        limiter = middleware._get_limiter("/api/unknown")
        assert limiter.rate == 60
        assert limiter.period == 60
    
    @pytest.mark.asyncio
    async def test_dispatch_skip_health_check(self):
        """测试中间件 - 跳过健康检查"""
        app = FastAPI()
        
        @app.get("/health")
        async def health():
            return {"status": "ok"}
        
        middleware = RateLimitMiddleware(app)
        client = TestClient(app)
        
        # 健康检查端点不应该被限流
        for i in range(100):
            response = client.get("/health")
            assert response.status_code == 200
    
    @pytest.mark.asyncio
    async def test_dispatch_rate_limit_exceeded(self):
        """测试中间件 - 速率限制超出"""
        app = FastAPI()
        
        # 添加中间件
        app.add_middleware(
            RateLimitMiddleware,
            default_rate=1,
            default_period=60
        )
        
        @app.get("/api/test")
        async def test_endpoint():
            return {"message": "ok"}
        
        client = TestClient(app)
        
        # 第一个请求应该成功
        response = client.get("/api/test")
        assert response.status_code == 200
        
        # 第二个请求应该被限流
        response = client.get("/api/test")
        assert response.status_code == 429
        assert "retry_after" in response.json()
    
    @pytest.mark.asyncio
    async def test_dispatch_rate_limit_headers(self):
        """测试中间件 - 速率限制响应头"""
        app = FastAPI()
        
        # 添加中间件
        app.add_middleware(
            RateLimitMiddleware,
            default_rate=10,
            default_period=60
        )
        
        @app.get("/api/test")
        async def test_endpoint():
            return {"message": "ok"}
        
        client = TestClient(app)
        
        response = client.get("/api/test")
        assert response.status_code == 200
        assert "X-RateLimit-Limit" in response.headers
        assert "X-RateLimit-Period" in response.headers
        assert response.headers["X-RateLimit-Limit"] == "10"
        assert response.headers["X-RateLimit-Period"] == "60"


class TestRateLimitExceeded:
    """测试 RateLimitExceeded 异常"""
    
    def test_init(self):
        """测试初始化"""
        exc = RateLimitExceeded(retry_after=30)
        assert exc.status_code == 429
        assert "30" in exc.detail
        assert exc.retry_after == 30


def test_parse_rate_limit_supports_seconds_minutes_hours():
    assert parse_rate_limit("10/minute") == (10, 60)
    assert parse_rate_limit("100/hour") == (100, 3600)
    assert parse_rate_limit("5/second") == (5, 1)
    assert parse_rate_limit(" 120 / minutes ") == (120, 60)


def test_parse_rate_limit_falls_back_on_invalid_values():
    assert parse_rate_limit("") == (60, 60)
    assert parse_rate_limit("fast") == (60, 60)
    assert parse_rate_limit("0/minute") == (60, 60)
    assert parse_rate_limit("10/day") == (60, 60)


def test_readiness_http_backoff_cannot_consume_write_budget():
    from fastapi.testclient import TestClient
    app=FastAPI()
    app.add_middleware(RateLimitMiddleware)
    @app.get("/api/projects/{project_id}/production-readiness")
    def readiness(project_id:int):
        return {"status":"blocked"}
    @app.post("/api/projects/{project_id}/produce")
    def produce(project_id:int):
        return {"accepted":True}
    with TestClient(app) as client:
        for _ in range(12):
            result=client.get("/api/projects/6/production-readiness")
            assert result.status_code==200 and result.json()["status"]=="blocked"
        result=client.get("/api/projects/7/production-readiness")
        assert result.status_code==429
        assert 1 <= int(result.headers["Retry-After"]) <= 60
        assert result.json()["retry_after"]==int(result.headers["Retry-After"])
        assert client.post("/api/projects/6/produce").status_code==200
