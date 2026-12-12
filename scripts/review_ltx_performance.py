"""Compare head turns and expression coefficients in local single-person LTX drafts."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.services import ltx_performance as performance


def _write_new(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as work:
        temp = Path(work) / "new"
        temp.write_bytes(data)
        os.link(temp, path)


def install(path):
    if path.exists():
        performance.verify_model(performance._read(path, performance.MODEL_BYTES))
        return
    with urllib.request.urlopen(performance.MODEL_URL, timeout=60) as response:
        data = response.read(performance.MODEL_BYTES + 1)
    performance.verify_model(data)
    _write_new(path, data)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--download", action="store_true", help="Install the pinned 3.76 MB Face Landmarker"
    )
    mode.add_argument("--take", type=Path, help="Directory with a generated preview.json and MP4")
    parser.add_argument(
        "--baseline", type=Path, help="Matching draft made without additional references"
    )
    parser.add_argument("--model", type=Path, default=performance.FACE_MODEL)
    parser.add_argument(
        "--output", type=Path, help="Write a new measurements JSON outside production directories"
    )
    args = parser.parse_args(argv)
    try:
        if args.download:
            if args.baseline or args.output:
                parser.error("--baseline and --output require --take")
            install(args.model)
            print(f"Verified {args.model}")
            return
        if args.output:
            from src.config import settings

            if args.output.exists() or args.output.is_symlink():
                parser.error("Choose a new output file")
            if args.output.resolve().is_relative_to(
                (Path(settings.STORAGE_PATH) / "projects").resolve()
            ):
                parser.error("Keep draft measurements outside production projects")
            if args.output.suffix != ".json" or args.output.name.endswith(".quality.json"):
                parser.error("Use a .json filename distinct from production quality reports")
        result = performance.review(args.take, baseline=args.baseline, model=args.model)
        data = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
        if args.output:
            _write_new(args.output, (data + "\n").encode("utf-8"))
            print(args.output)
        else:
            print(data)
    except ImportError as exc:
        parser.error(f"Install the performance extra with pip install -e '.[performance]': {exc}")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
