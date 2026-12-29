"""Local adapter for the pinned shuohao novel-storyboard module."""
import json
from pathlib import Path
import shutil
import subprocess


def audit_storyboard(scenes: list[dict]) -> dict:
    node = shutil.which("node")
    if not node:
        return {"status": "unavailable", "error": "分镜检查需要 Node.js 18 或以上版本"}
    adapter = Path(__file__).resolve().parents[2] / "scripts" / "audit_local_storyboard.mjs"
    try:
        proc = subprocess.run(
            [node, str(adapter)], input=json.dumps({"scenes": scenes}, ensure_ascii=False),
            encoding="utf-8", capture_output=True, timeout=12, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {"status": "unavailable", "error": f"分镜检查执行失败：{type(exc).__name__}"}
