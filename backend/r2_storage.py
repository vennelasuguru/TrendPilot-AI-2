"""Optional Cloudflare R2 backing store for generated application media."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile


class R2ConfigurationError(RuntimeError):
    pass


def _settings():
    bucket = os.getenv("CLOUDFLARE_R2_BUCKET", "").strip()
    access_key = os.getenv("CLOUDFLARE_R2_ACCESS_KEY_ID", "").strip()
    secret_key = os.getenv("CLOUDFLARE_R2_SECRET_ACCESS_KEY", "").strip()
    account_id = os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip()
    configured = (bucket, access_key, secret_key)
    if not any(configured):
        return None
    if not all(configured) or not account_id:
        raise R2ConfigurationError(
            "R2 needs CLOUDFLARE_ACCOUNT_ID, CLOUDFLARE_R2_BUCKET, "
            "CLOUDFLARE_R2_ACCESS_KEY_ID, and CLOUDFLARE_R2_SECRET_ACCESS_KEY."
        )
    return bucket, access_key, secret_key, account_id


def enabled() -> bool:
    return _settings() is not None


def _client(settings):
    try:
        import boto3
        from botocore.config import Config
    except ImportError as exc:
        raise R2ConfigurationError("Install boto3 to use configured R2 storage.") from exc
    bucket, access_key, secret_key, account_id = settings
    client = boto3.client(
        "s3", endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
        aws_access_key_id=access_key, aws_secret_access_key=secret_key,
        region_name="auto", config=Config(signature_version="s3v4", retries={"max_attempts": 3}),
    )
    return client, bucket


def _key(path: Path, root: Path) -> str:
    resolved = path.resolve()
    base = root.resolve()
    try:
        relative = resolved.relative_to(base)
    except ValueError as exc:
        raise ValueError("Media path must be inside the configured output directory.") from exc
    key = relative.as_posix()
    if not key or key.startswith("../"):
        raise ValueError("Invalid R2 media key.")
    return key


def upload_file(path: str | Path, root: str | Path) -> None:
    settings = _settings()
    if settings is None:
        return
    source, base = Path(path), Path(root)
    if not source.is_file():
        raise FileNotFoundError(source)
    client, bucket = _client(settings)
    client.upload_file(str(source), bucket, _key(source, base))


def ensure_local(path: str | Path, root: str | Path) -> bool:
    """Hydrate a missing authorized file from R2; return whether it exists."""
    target, base = Path(path), Path(root)
    if target.is_file():
        return True
    settings = _settings()
    if settings is None:
        return False
    client, bucket = _client(settings)
    key = _key(target, base)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".r2-", dir=str(target.parent))
    os.close(fd)
    try:
        client.download_file(bucket, key, temp_name)
        Path(temp_name).replace(target)
    except Exception:
        Path(temp_name).unlink(missing_ok=True)
        raise
    return target.is_file()


def delete_file(path: str | Path, root: str | Path) -> None:
    settings = _settings()
    if settings is None:
        return
    client, bucket = _client(settings)
    client.delete_object(Bucket=bucket, Key=_key(Path(path), Path(root)))


def sync_tree(folder: str | Path, root: str | Path) -> None:
    folder, root = Path(folder), Path(root)
    if not folder.exists():
        return
    for path in folder.rglob("*"):
        if path.is_file():
            upload_file(path, root)


def delete_tree(folder: str | Path, root: str | Path) -> None:
    settings = _settings()
    if settings is None:
        return
    client, bucket = _client(settings)
    prefix = _key(Path(folder), Path(root)).rstrip("/") + "/"
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        objects = [{"Key": item["Key"]} for item in page.get("Contents", [])]
        if objects:
            client.delete_objects(Bucket=bucket, Delete={"Objects": objects, "Quiet": True})


def delete_tree(folder: str | Path, root: str | Path) -> None:
    settings = _settings()
    if settings is None:
        return
    client, bucket = _client(settings)
    prefix = _key(Path(folder), Path(root)).rstrip("/") + "/"
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        objects = [{"Key": item["Key"]} for item in page.get("Contents", [])]
        if objects:
            client.delete_objects(Bucket=bucket, Delete={"Objects": objects, "Quiet": True})
