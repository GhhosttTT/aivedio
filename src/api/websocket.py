"""
WebSocket 实时通信

提供实时任务进度和状态更新推送
"""

import asyncio
import json
import os
from typing import Dict, Set
from datetime import datetime

from fastapi import WebSocket
from loguru import logger


class ConnectionManager:
    """
    WebSocket 连接管理器
    
    管理所有活跃的 WebSocket 连接，支持按项目 ID 分组
    """
    
    def __init__(self):
        """初始化连接管理器"""
        # 存储所有活跃连接：{project_id: {websocket1, websocket2, ...}}
        self.active_connections: Dict[int, Set[WebSocket]] = {}
        # Backward-compatible alias used by older property tests and debug tooling.
        self._connections = self.active_connections
        # 心跳任务：{websocket: task}
        self.heartbeat_tasks: Dict[WebSocket, asyncio.Task] = {}
        # 心跳间隔（秒）
        self.heartbeat_interval = 30
        # 心跳超时（秒）
        self.heartbeat_timeout = 60
        # 单条消息发送上限（秒），避免慢客户端阻塞整个广播
        self.send_timeout = 5.0
    
    async def connect(self, websocket: WebSocket, project_id: int):
        """
        接受新的 WebSocket 连接
        
        Args:
            websocket: WebSocket 连接对象
            project_id: 项目 ID
        """
        await websocket.accept()
        
        # 添加到连接池
        if project_id not in self.active_connections:
            self.active_connections[project_id] = set()
        self.active_connections[project_id].add(websocket)
        
        # 启动心跳任务
        heartbeat_task = asyncio.create_task(self._heartbeat(websocket, project_id))
        self.heartbeat_tasks[websocket] = heartbeat_task
        
        logger.info(f"WebSocket 连接建立: project_id={project_id}, total_connections={len(self.active_connections[project_id])}")
        
        # 发送连接成功消息
        delivered = await self.send_personal_message(
            websocket,
            {
                "type": "connected",
                "project_id": project_id,
                "message": "连接成功",
                "timestamp": datetime.now().isoformat()
            }
        )
        if not delivered:
            self.disconnect(websocket, project_id)
    
    def disconnect(self, websocket: WebSocket, project_id: int):
        """
        断开 WebSocket 连接
        
        Args:
            websocket: WebSocket 连接对象
            project_id: 项目 ID
        """
        # 取消心跳任务
        if websocket in self.heartbeat_tasks:
            self.heartbeat_tasks[websocket].cancel()
            del self.heartbeat_tasks[websocket]
        
        # 从连接池移除
        if project_id in self.active_connections:
            self.active_connections[project_id].discard(websocket)
            
            # 如果该项目没有连接了，删除项目键
            if not self.active_connections[project_id]:
                del self.active_connections[project_id]
        
        logger.info(f"WebSocket 连接断开: project_id={project_id}")
    
    async def send_personal_message(self, websocket: WebSocket, message: dict) -> bool:
        """
        发送消息给指定连接
        
        Args:
            websocket: WebSocket 连接对象
            message: 消息内容（字典）
        """
        try:
            await asyncio.wait_for(
                websocket.send_json(message),
                timeout=self.send_timeout,
            )
            return True
        except Exception as e:
            logger.error(f"发送个人消息失败: {e}")
            return False
    
    async def broadcast(self, project_id: int, message: dict):
        """
        广播消息给指定项目的所有连接
        
        Args:
            project_id: 项目 ID
            message: 消息内容（字典）
        """
        if project_id not in self.active_connections:
            logger.debug(f"项目 {project_id} 没有活跃连接，跳过广播")
            return
        
        # 并发发送，避免一个慢连接阻塞同一项目的其他客户端。
        targets = list(self.active_connections[project_id])
        results = await asyncio.gather(
            *(self.send_personal_message(websocket, message) for websocket in targets),
            return_exceptions=False,
        )
        for websocket, delivered in zip(targets, results):
            if not delivered:
                self.disconnect(websocket, project_id)
        
        logger.debug(f"广播消息到项目 {project_id}: {len(self.active_connections.get(project_id, []))} 个连接")
    
    async def _heartbeat(self, websocket: WebSocket, project_id: int):
        """
        心跳机制
        
        定期发送心跳消息，保持连接活跃
        
        Args:
            websocket: WebSocket 连接对象
            project_id: 项目 ID
        """
        try:
            while True:
                await asyncio.sleep(self.heartbeat_interval)
                
                # 发送心跳消息
                delivered = await self.send_personal_message(
                    websocket,
                    {
                        "type": "heartbeat",
                        "timestamp": datetime.now().isoformat()
                    }
                )

                if not delivered:
                    self.disconnect(websocket, project_id)
                    return
                
                logger.debug(f"发送心跳: project_id={project_id}")
        
        except asyncio.CancelledError:
            logger.debug(f"心跳任务取消: project_id={project_id}")
        except Exception as e:
            logger.error(f"心跳任务异常: {e}")
            self.disconnect(websocket, project_id)
    
    def get_connection_count(self, project_id: int = None) -> int:
        """
        获取连接数量
        
        Args:
            project_id: 项目 ID（可选，如果不提供则返回总连接数）
        
        Returns:
            连接数量
        """
        if project_id is not None:
            return len(self.active_connections.get(project_id, set()))
        else:
            return sum(len(connections) for connections in self.active_connections.values())


# 全局连接管理器实例
manager = ConnectionManager()
TASK_EVENT_CHANNEL = "aivideo:project-events"


_event_redis_client = None
_event_redis_module = None
_event_redis_url = None
_event_redis_pid = None


def _get_event_redis_client(redis_module, url: str):
    """Reuse one publish connection per process instead of connecting per event."""
    global _event_redis_client, _event_redis_module, _event_redis_url, _event_redis_pid
    pid = os.getpid()
    if (
        _event_redis_client is None
        or _event_redis_module is not redis_module
        or _event_redis_url != url
        or _event_redis_pid != pid
    ):
        previous = _event_redis_client
        if previous is not None:
            close = getattr(previous, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        _event_redis_client = redis_module.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=1,
            socket_timeout=1,
        )
        _event_redis_module = redis_module
        _event_redis_url = url
        _event_redis_pid = pid
    return _event_redis_client


def _reset_event_redis_client() -> None:
    global _event_redis_client, _event_redis_module, _event_redis_url, _event_redis_pid
    client = _event_redis_client
    if client is not None:
        close = getattr(client, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
    _event_redis_client = None
    _event_redis_module = None
    _event_redis_url = None
    _event_redis_pid = None


def publish_project_event(project_id: int, message: dict) -> bool:
    """Publish a task event through Redis so worker and API processes can share it."""
    payload = json.dumps({"project_id": project_id, "message": message}, ensure_ascii=False)
    try:
        import redis
        from src.config import settings

        client = _get_event_redis_client(
            redis,
            getattr(settings, "REDIS_URL", "redis://localhost:6379/0"),
        )
        client.publish(TASK_EVENT_CHANNEL, payload)
        return True
    except Exception as exc:
        _reset_event_redis_client()
        # Preserve local development behavior when Redis is intentionally absent.
        logger.debug(f"Redis 任务事件发布失败，回退到本地连接: {exc}")
        try:
            asyncio.run(manager.broadcast(project_id, message))
            return True
        except Exception as fallback_exc:
            logger.debug(f"本地任务事件广播失败: {fallback_exc}")
            return False


async def redis_event_listener(stop_event: asyncio.Event) -> None:
    """Forward worker-published Redis events to WebSockets in this API process."""
    try:
        import redis.asyncio as redis_async
        from src.config import settings
    except ImportError:
        logger.warning("未安装 redis，跨进程 WebSocket 事件桥接未启用")
        return

    while not stop_event.is_set():
        client = None
        pubsub = None
        retry = False
        try:
            client = redis_async.from_url(
                getattr(settings, "REDIS_URL", "redis://localhost:6379/0"),
                decode_responses=True,
                socket_connect_timeout=1,
                socket_timeout=2,
            )
            await client.ping()
            pubsub = client.pubsub()
            await pubsub.subscribe(TASK_EVENT_CHANNEL)
            logger.info("Redis WebSocket 事件桥接已启动")
            while not stop_event.is_set():
                item = await pubsub.get_message(
                    ignore_subscribe_messages=True,
                    timeout=1.0,
                )
                if not item or item.get("type") != "message":
                    continue
                try:
                    envelope = json.loads(item.get("data", "{}"))
                    project_id = int(envelope["project_id"])
                    message = envelope["message"]
                    if isinstance(message, dict):
                        await manager.broadcast(project_id, message)
                except (TypeError, ValueError, KeyError, json.JSONDecodeError) as exc:
                    logger.warning(f"忽略格式错误的 Redis 任务事件: {exc}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug(f"Redis WebSocket 事件桥接暂不可用: {exc}")
            retry = True
        finally:
            if pubsub is not None:
                try:
                    await pubsub.close()
                except Exception:
                    pass
            if client is not None:
                try:
                    close = getattr(client, "aclose", None)
                    if callable(close):
                        await close()
                except Exception:
                    pass

        # Release failed connection resources before waiting to reconnect.
        if retry:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass


async def send_status_update(project_id: int, status: str, progress: float = None, current_step: str = None):
    """
    发送状态更新消息
    
    Args:
        project_id: 项目 ID
        status: 任务状态
        progress: 进度（0.0-1.0）
        current_step: 当前步骤描述
    """
    message = {
        "type": "status_update",
        "project_id": project_id,
        "status": status,
        "timestamp": datetime.now().isoformat()
    }
    
    if progress is not None:
        message["progress"] = progress
    
    if current_step is not None:
        message["current_step"] = current_step
    
    await manager.broadcast(project_id, message)


async def send_progress_update(project_id: int, progress: float, current_step: str):
    """
    发送进度更新消息
    
    Args:
        project_id: 项目 ID
        progress: 进度（0.0-1.0）
        current_step: 当前步骤描述
    """
    message = {
        "type": "progress_update",
        "project_id": project_id,
        "progress": progress,
        "current_step": current_step,
        "timestamp": datetime.now().isoformat()
    }
    
    await manager.broadcast(project_id, message)


async def send_completion_notification(project_id: int, result: dict = None):
    """
    发送完成通知
    
    Args:
        project_id: 项目 ID
        result: 结果数据（可选）
    """
    message = {
        "type": "completion",
        "project_id": project_id,
        "message": "任务完成",
        "timestamp": datetime.now().isoformat()
    }
    
    if result is not None:
        message["result"] = result
    
    await manager.broadcast(project_id, message)


async def send_error_notification(project_id: int, error: str):
    """
    发送错误通知
    
    Args:
        project_id: 项目 ID
        error: 错误信息
    """
    message = {
        "type": "error",
        "project_id": project_id,
        "error": error,
        "timestamp": datetime.now().isoformat()
    }
    
    await manager.broadcast(project_id, message)
