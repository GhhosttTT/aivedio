"""Rollback-aware publication of staged media and its companion reports."""

from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

from src.utils.logger import get_logger

logger = get_logger(__name__)


def publish_artifacts(
    pairs: list[tuple[Path | None, Path]],
    *,
    finalize: Callable[[], None] | None = None,
    description: str = "media batch",
) -> None:
    """Replace a locked batch, restoring all prior versions on write or commit errors.

    The caller owns the destination locks. A missing source denotes deliberate
    removal of stale evidence. The last operation of finalize must be the
    database commit. Only best-effort cleanup follows a successful commit.
    """
    targets = [path.resolve() for _, path in pairs]
    sources = [path.resolve() for path, _ in pairs if path is not None]
    if (len(set(targets)) != len(targets) or len(set(sources)) != len(sources)
            or set(sources).intersection(targets)):
        raise ValueError("Staged and published artifacts must have distinct paths")
    for path in sources:
        if not path.is_file():
            raise FileNotFoundError(f"Missing staged artifact: {path}")
    for path in targets:
        if path.exists() and not path.is_file():
            raise ValueError(f"Artifact destination is not a file: {path}")
    backups: list[tuple[Path | None, Path]] = []
    try:
        for source, destination in pairs:
            destination.parent.mkdir(parents=True, exist_ok=True)
            backup = None
            if destination.exists():
                backup = destination.with_name(f".{destination.name}.{uuid4().hex}.bak")
                destination.replace(backup)
            backups.append((backup, destination))
            if source is not None:
                source.replace(destination)
        if finalize is not None:
            finalize()
    except Exception as exc:
        failures = []
        for backup, destination in reversed(backups):
            try:
                if backup is not None:
                    backup.replace(destination)
                else:
                    destination.unlink(missing_ok=True)
            except OSError as restore_error:
                # Preserve any un-restored backup for manual recovery, and
                # continue restoring the other shots and their sidecars.
                failures.append(f"{destination} ({restore_error})")
        detail = f" Rollback incomplete: {', '.join(failures)}" if failures else ""
        raise RuntimeError(f"Could not publish the {description}: {exc}.{detail}") from exc
    for backup, _ in backups:
        if backup is not None:
            remove_temporary_file(backup)


def remove_temporary_file(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Could not remove temporary media artifact {}: {}", path, exc)
