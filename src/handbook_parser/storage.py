"""Atomic JSON and manifest storage helpers."""

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .models import Manifest


def atomic_write_json(path: Path, value: Any) -> None:
    """Write JSON through a sibling temporary file and atomically replace the target."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_name, path)
    except BaseException:
        Path(temporary_name).unlink(missing_ok=True)
        raise


def load_manifest(path: Path) -> Manifest:
    with path.open(encoding="utf-8") as stream:
        return Manifest.from_dict(json.load(stream))


def save_manifest(path: Path, manifest: Manifest) -> None:
    atomic_write_json(path, manifest.to_dict())


def write_failures(path: Path, manifest: Manifest) -> None:
    failures = [
        {
            "order": item.order,
            "slug": item.slug,
            "url": item.canonical_url,
            "attempts": item.attempts,
            "error": item.last_error,
        }
        for item in manifest.lessons
        if item.status == "failed"
    ]
    atomic_write_json(path, {"failure_count": len(failures), "failures": failures})
