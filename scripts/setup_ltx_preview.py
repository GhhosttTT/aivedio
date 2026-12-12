"""Explicitly download or verify the pinned, optional LTX-Video preview assets."""

import argparse
import http.client
import os
import shutil
import stat
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.services.ltx_preview_assets import ASSETS, MODEL_DIR, Asset
from src.utils.atomic_json import json_update_lock


def append_response(asset: Asset, partial: Path, offset: int, response) -> None:
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(partial, flags, 0o600), "ab") as output:
        info = os.fstat(output.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != offset:
            raise ValueError(f"Unsafe or changed partial file: {partial}")
        while block := response.read(2 * 1024 * 1024):
            if output.tell() + len(block) > asset.size:
                raise ValueError(f"{asset.name}: oversized response")
            output.write(block)
            if output.tell() % (128 * 1024 * 1024) == 0:
                print(f"{asset.name}: {output.tell() / asset.size:.0%}", flush=True)
        if output.tell() != asset.size:
            raise ConnectionError(f"{asset.name}: interrupted download")


def transfer(asset: Asset, partial: Path, source: str) -> None:
    if partial.is_symlink() or (
        partial.exists() and (not partial.is_file() or partial.stat().st_nlink != 1)
    ):
        raise ValueError(f"Refusing to write to linked or special file {partial}")
    offset = partial.stat().st_size if partial.exists() else 0
    if offset >= asset.size:
        return
    headers = {"Accept-Encoding": "identity"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    request = urllib.request.Request(asset.url(source), headers=headers)
    with urllib.request.urlopen(request, timeout=60) as response:
        expected = f"bytes {offset}-{asset.size - 1}/{asset.size}"
        if response.status == 200 and offset:
            # Never truncate a previous partial if the server ignores Range.
            if shutil.disk_usage(partial.parent).free < asset.size:
                raise ValueError(f"{asset.name}: insufficient space for a full retry")
            with tempfile.TemporaryDirectory(dir=partial.parent) as temp:
                fresh = Path(temp) / "full"
                append_response(asset, fresh, 0, response)
                asset.verify(fresh)
                fresh.replace(partial)
            return
        if response.status == 206:
            if response.headers.get("Content-Range") != expected:
                raise ValueError(f"{asset.name}: unexpected range response")
        elif response.status != 200:
            raise ValueError(f"{asset.name}: unexpected HTTP status {response.status}")
        append_response(asset, partial, offset, response)


def install(asset: Asset, root: Path, source: str = "huggingface") -> None:
    path = root / asset.name
    if not path.parent.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Model directory escapes root: {path.parent}")
    with json_update_lock(path):
        if path.is_symlink():
            raise ValueError(f"Refusing to replace link {path}")
        if path.exists():
            asset.verify(path)
            return
        partial = path.with_name(path.name + ".part")
        for attempt in range(4):
            try:
                transfer(asset, partial, source)
                break
            except (OSError, http.client.HTTPException):
                if attempt == 3:
                    raise
                time.sleep(2**attempt)
        try:
            asset.verify(partial)
        except ValueError as error:
            folder = Path(tempfile.mkdtemp(prefix=".invalid-", dir=path.parent))
            partial.rename(folder / partial.name)
            raise ValueError(
                f"{error}. Quarantined in {folder}. Retry to download again."
            ) from error
        os.link(partial, path)
        partial.unlink()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, default=MODEL_DIR)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true", help="Check sizes and SHA-256 offline")
    action.add_argument("--download", action="store_true", help="Install missing files (11.24 GB)")
    parser.add_argument("--source", choices=["huggingface", "modelscope"], default="huggingface")
    args = parser.parse_args(argv)
    root = args.model_dir
    if args.download:
        root.mkdir(parents=True, exist_ok=True)
        remaining = sum(
            max(0, asset.size - (part.stat().st_size if part.is_file() else 0))
            for asset in ASSETS
            if not (root / asset.name).exists()
            for part in [root / (asset.name + ".part")]
        )
        if shutil.disk_usage(root).free < remaining:
            parser.error(f"Not enough disk space for {remaining} bytes")
    failed = False
    for asset in ASSETS:
        try:
            if args.download:
                install(asset, root, args.source)
            else:
                asset.verify(root / asset.name)
            print(f"OK {asset.name}", flush=True)
        except (ValueError, OSError, http.client.HTTPException) as error:
            print(f"ERROR {error}", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
