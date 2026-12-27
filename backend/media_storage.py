"""Durable media blobs backed by the application's PostgreSQL database."""
from __future__ import annotations

import os
import hashlib
from pathlib import Path
import tempfile
from datetime import datetime, timezone
from typing import Callable


_connect: Callable | None = None
_enabled = False
EPHEMERAL_FILENAMES = frozenset({"source.mp4"})
EPHEMERAL_SUFFIXES = frozenset({".wav", ".mp3", ".txt"})


def is_ephemeral_media(path: str | Path) -> bool:
    """Return True for intermediate render/audio/TTS files that must not be stored in PostgreSQL."""
    name = Path(path).name.casefold()
    if name in EPHEMERAL_FILENAMES or Path(name).suffix in EPHEMERAL_SUFFIXES:
        return True
    if name.endswith(".timings.json"):
        return True
    if ".compress-" in name and name.endswith(".mp4"):
        return True
    return False


def configure(connect: Callable, enabled: bool) -> None:
    """Use the application's database connection and enable persistence on PostgreSQL."""
    global _connect, _enabled
    _connect = connect
    _enabled = bool(enabled)


def enabled() -> bool:
    return _enabled and _connect is not None


def _key(path: str | Path, root: str | Path) -> str:
    media_path = Path(path).resolve()
    output_root = Path(root).resolve()
    try:
        relative = media_path.relative_to(output_root)
    except ValueError as exc:
        raise ValueError("Media path must be inside the configured output directory.") from exc
    key = relative.as_posix()
    if not key or key == "." or key.startswith("../"):
        raise ValueError("Invalid media key.")
    return key


def store_file(path: str | Path, root: str | Path, *, replace_existing: bool = False) -> bool:
    """Persist one local file. Skips ephemeral render/audio files and unchanged duplicates."""
    if not enabled():
        return False
    source = Path(path)
    if is_ephemeral_media(source):
        return False
    key = _key(source, root)
    if not source.is_file():
        raise FileNotFoundError(source)
    content = source.read_bytes()
    with _connect() as connection:
        existing = connection.execute(
            "SELECT content FROM media_blobs WHERE key=?", (key,)
        ).fetchone()
        if existing is not None:
            if not replace_existing:
                return False
            existing_content = existing["content"] if isinstance(existing, dict) else existing[0]
            if hashlib.sha256(bytes(existing_content)).digest() == hashlib.sha256(content).digest():
                return False
        timestamp = datetime.now(timezone.utc).isoformat()
        connection.execute(
            """INSERT INTO media_blobs(key,content,updated_at) VALUES(?,?,?)
               ON CONFLICT(key) DO UPDATE SET content=excluded.content,updated_at=excluded.updated_at""",
            (key, content, timestamp),
        )
    return True


def ensure_local(path: str | Path, root: str | Path) -> bool:
    """Restore a missing local cache file from PostgreSQL."""
    target = Path(path)
    if target.is_file():
        return True
    if not enabled():
        return False
    key = _key(target, root)
    with _connect() as connection:
        row = connection.execute(
            "SELECT content FROM media_blobs WHERE key=?", (key,)
        ).fetchone()
    if not row:
        return False
    content = bytes(row["content"] if isinstance(row, dict) else row[0])
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".media-", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as temporary:
            temporary.write(content)
        Path(temp_name).replace(target)
    except Exception:
        Path(temp_name).unlink(missing_ok=True)
        raise
    return target.is_file()


def read_file(path: str | Path, root: str | Path) -> bytes | None:
    """Read a durable blob without depending on the local cache filesystem."""
    if not enabled():
        return None
    key = _key(path, root)
    with _connect() as connection:
        row = connection.execute(
            "SELECT content FROM media_blobs WHERE key=?", (key,)
        ).fetchone()
    if not row:
        return None
    return bytes(row["content"] if isinstance(row, dict) else row[0])


def delete_tree(folder: str | Path, root: str | Path) -> None:
    delete_trees((folder,), root)


def delete_trees(folders, root: str | Path) -> None:
    """Delete several media trees in one storage transaction."""
    if not enabled():
        return
    prefixes = [_key(folder, root).rstrip("/") for folder in folders]
    if not prefixes:
        return
    with _connect() as connection:
        for prefix in prefixes:
            connection.execute(
                "DELETE FROM media_blobs WHERE key=? OR key LIKE ?",
                (prefix, prefix + "/%"),
            )


def delete_keys(keys) -> int:
    """Delete exact media keys after the caller has verified database references."""
    if not enabled():
        return 0
    keys = tuple(dict.fromkeys(str(key) for key in keys if key))
    if not keys:
        return 0
    deleted = 0
    with _connect() as connection:
        for key in keys:
            result = connection.execute("DELETE FROM media_blobs WHERE key=?", (key,))
            deleted += max(0, int(result.rowcount or 0))
    return deleted


def sync_tree(folder: str | Path, root: str | Path, *, replace_existing: bool = False) -> tuple[int, list[str]]:
    """Copy a tree into PostgreSQL; skips ephemeral files and returns stored count + failed keys."""
    folder, root = Path(folder), Path(root)
    if not enabled() or not folder.exists():
        return 0, []
    stored = 0
    errors = []
    with _connect() as connection:
        for path in folder.rglob("*"):
            if not path.is_file() or is_ephemeral_media(path):
                continue
            key = _key(path, root)
            try:
                existing = connection.execute(
                    "SELECT content FROM media_blobs WHERE key=?", (key,)
                ).fetchone()
                content = path.read_bytes()
                if existing is not None:
                    if not replace_existing:
                        continue
                    existing_content = existing["content"] if isinstance(existing, dict) else existing[0]
                    if hashlib.sha256(bytes(existing_content)).digest() == hashlib.sha256(content).digest():
                        continue
            except OSError:
                errors.append(key)
                continue
            timestamp = datetime.now(timezone.utc).isoformat()
            connection.execute(
                """INSERT INTO media_blobs(key,content,updated_at) VALUES(?,?,?)
                   ON CONFLICT(key) DO UPDATE SET content=excluded.content,updated_at=excluded.updated_at""",
                (key, content, timestamp),
            )
            stored += 1
    return stored, errors
