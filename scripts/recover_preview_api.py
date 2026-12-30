"""Run from this checkout with python scripts/recover_preview_api.py --project 7.

Default is read-only. --restart replaces only the idle, single-process localhost
development API. Never modifies media, signatures, Celery jobs or ComfyUI.
"""
import argparse
import json
from pathlib import Path
import os
import subprocess
import sys
import time
import urllib.request

import psutil

ROOT = Path(__file__).resolve().parents[1]
ARGS = ["-m", "uvicorn", "src.api.app:app", "--host", "127.0.0.1", "--port", "8000"]
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def coverage(project):
    from src.database.models import Scene
    from src.database.session import get_db_session
    from src.services.local_previews import preview_catalog, scene_inventory
    from src.utils.storage import storage_manager

    sessions = get_db_session()
    try:
        db = next(sessions)
        scenes = db.query(Scene).filter(Scene.project_id == project).all()
        if not scenes:
            raise RuntimeError("该项目没有分镜，请核对项目编号和数据库。")
        root = storage_manager.base_path.resolve() / "projects" / str(project)
        clips = preview_catalog(root, {s.id: s.scene_number for s in scenes})
        _, rows = scene_inventory(root, scenes, clips, allow_trimming=True)
        return sum(row["versions"] > 0 for row in rows), len(rows)
    finally:
        sessions.close()


def matches(process):
    args = process.cmdline()[1:]
    return (args in (ARGS, ARGS + ["--no-access-log"])
            and Path(process.cwd()).resolve() == ROOT
            and Path(process.exe()).resolve() == Path(sys.executable).resolve())


def listener():
    found = {c.pid for c in psutil.net_connections(kind="tcp")
             if c.status == psutil.CONN_LISTEN and c.laddr.port == 8000
             and c.laddr.ip == "127.0.0.1"}
    if len(found) != 1 or None in found:
        raise RuntimeError("无法确认本机 8000 端口的项目服务，未操作。")
    process = psutil.Process(found.pop())
    if not matches(process):
        raise RuntimeError("运行目录、解释器或启动参数不同，保留现有服务。")
    return process


def healthy(port):
    from src.services.local_previews import PREVIEW_SIGNATURE_VERSION
    try:
        with HTTP.open(f"http://127.0.0.1:{port}/health", timeout=2) as response:
            data = json.load(response)
            return data.get("status") == "healthy" and data.get("preview_signature_version") == PREVIEW_SIGNATURE_VERSION
    except (OSError, ValueError):
        return False


def wait_ready(child, port):
    for _ in range(120):
        if child.poll() is not None:
            break
        if healthy(port) and any(c.status == psutil.CONN_LISTEN and c.laddr.port == port
                                 for c in psutil.Process(child.pid).net_connections(kind="tcp")):
            return
        time.sleep(1)
    raise RuntimeError("新服务启动失败，请检查 runtime_logs/preview-recovery.log。")


def restart():
    import socket
    old = listener()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    (ROOT / "runtime_logs").mkdir(exist_ok=True)
    with (ROOT / "runtime_logs/preview-recovery.log").open("ab") as log:
        def launch(port):
            args = [sys.executable, *ARGS[:-1], str(port), "--no-access-log"]
            return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=log,
                                    stderr=log, creationflags=flags, cwd=ROOT)

        # Verify startup before touching the existing server.
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        probe = launch(port)
        try:
            wait_ready(probe, port)
        finally:
            if probe.poll() is None:
                probe.terminate()
                probe.wait(timeout=15)
        for _ in range(20):
            if listener() != old:
                raise RuntimeError("服务已被替换，取消重启。")
            if not any(c.laddr.port == 8000 and c.status == psutil.CONN_ESTABLISHED
                       for c in old.net_connections(kind="tcp")):
                break
            time.sleep(1)
        else:
            raise RuntimeError("接口正在使用，请关闭项目页面，等当前操作完成后再试。")
        if old.children() or any(c.status == psutil.CONN_ESTABLISHED and c.laddr.port == 8000
                                 for c in old.net_connections(kind="tcp")):
            raise RuntimeError("仍有子任务或活动连接，保留当前服务。")
        old.terminate()
        old.wait(timeout=15)
        replacement = launch(8000)
        wait_ready(replacement, 8000)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", type=int, required=True)
    parser.add_argument("--restart", action="store_true")
    args = parser.parse_args()
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    before = coverage(args.project)
    print(f"磁盘代码可识别 {before[0]}/{before[1]} 镜")
    if args.restart:
        if not before[0]:
            raise RuntimeError("未找到匹配当前分镜的素材，保留原服务。")
        restart()
        after = coverage(args.project)
        if after != before:
            raise RuntimeError("素材数量有变化，请刷新并核对分镜。")
        print(f"API 已重启并通过健康检查。请刷新 http://127.0.0.1:5173/projects/{args.project}/previews 核对镜头数。")


if __name__ == "__main__":
    main()
