from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class FileManifest:
    path: str
    inode: int
    size: int
    mtime_ns: int
    sha256: str


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def snapshot(root: str | Path) -> dict[str, FileManifest]:
    base = Path(root)
    manifest: dict[str, FileManifest] = {}
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames.sort()
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            stat = path.stat()
            rel = path.relative_to(base).as_posix()
            manifest[rel] = FileManifest(
                path=rel,
                inode=stat.st_ino,
                size=stat.st_size,
                mtime_ns=stat.st_mtime_ns,
                sha256=file_sha256(path),
            )
    return manifest


def diff_manifests(before: dict[str, FileManifest], after: dict[str, FileManifest]) -> list[dict[str, object]]:
    changes: list[dict[str, object]] = []
    for path in sorted(before.keys() - after.keys()):
        changes.append({"path": path, "change": "deleted", "before": before[path], "after": None})
    for path in sorted(after.keys() - before.keys()):
        changes.append({"path": path, "change": "added", "before": None, "after": after[path]})
    for path in sorted(before.keys() & after.keys()):
        if before[path] != after[path]:
            changes.append({"path": path, "change": "modified", "before": before[path], "after": after[path]})
    return changes
