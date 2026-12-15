import argparse
import hashlib
import os
import sqlite3
import sys
from pathlib import Path
from urllib.parse import quote, urlparse

import requests
from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))
load_dotenv()


TABLES = (
    "trends",
    "posts",
    "activity",
    "trend_history",
    "automation_state",
    "daily_generation_runs",
    "suggested_posts",
    "instagram_performance_cache",
    "suggestion_generation_runs",
)
MAX_IMAGE_BYTES = 20 * 1024 * 1024


def image_type(data):
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    return None, None


def read_remote_image(url):
    with requests.get(url, stream=True, timeout=60) as response:
        response.raise_for_status()
        chunks = []
        size = 0
        for chunk in response.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue
            size += len(chunk)
            if size > MAX_IMAGE_BYTES:
                raise RuntimeError(f"Image exceeds the 20 MB limit: {url}")
            chunks.append(chunk)
    return b"".join(chunks)


def local_image_path(image_path, source_outputs):
    filename = Path(urlparse(image_path).path).name
    candidates = [Path(image_path), source_outputs / filename]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def upload_image(data, render_url, token):
    content_type, extension = image_type(data)
    if not content_type:
        raise RuntimeError("Image is not a supported JPEG, PNG, or WebP file.")
    digest = hashlib.sha256(data).hexdigest()
    filename = f"migrated_{digest}{extension}"
    response = requests.put(
        f"{render_url}/api/admin/media/{quote(filename)}",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": content_type,
        },
        data=data,
        timeout=90,
    )
    if not response.ok:
        raise RuntimeError(
            f"Render image upload failed ({response.status_code}): "
            f"{response.text[:500]}"
        )
    return f"/media/{filename}"


def migrate_image(image_path, source_outputs, render_url, token):
    image_path = str(image_path or "").strip()
    if not image_path:
        return image_path

    if image_path.startswith("https://"):
        try:
            data = read_remote_image(image_path)
        except requests.RequestException as exc:
            print(f"Warning: could not download existing image {image_path}: {exc}")
            return image_path
    elif image_path.startswith("http://"):
        print(f"Warning: retaining non-HTTPS image reference {image_path}")
        return image_path
    else:
        local_path = local_image_path(image_path, source_outputs)
        if not local_path:
            print(f"Warning: local image file was not found: {image_path}")
            return image_path
        data = local_path.read_bytes()

    if not render_url or not token:
        raise RuntimeError(
            "Local/external images need RENDER_MEDIA_URL and "
            "MEDIA_MIGRATION_TOKEN so they can be copied to the Render disk."
        )
    return upload_image(data, render_url, token)


def migrate(source_path):
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url.startswith(("postgres://", "postgresql://")):
        raise RuntimeError("Set DATABASE_URL to the target PostgreSQL connection URL.")

    render_url = os.getenv("RENDER_MEDIA_URL", os.getenv("PUBLIC_BASE_URL", "")).rstrip("/")
    token = os.getenv("MEDIA_MIGRATION_TOKEN", "")
    source_path = source_path.resolve()
    if not source_path.is_file():
        raise RuntimeError(f"SQLite source database does not exist: {source_path}")

    source_outputs = source_path.parent.parent / "outputs"
    source = sqlite3.connect(
        f"file:{source_path.as_posix()}?mode=ro",
        uri=True,
    )
    source.row_factory = sqlite3.Row
    try:
        import app

        app.init_db()
        counts = {}
        with app.connect() as target:
            for table in TABLES:
                try:
                    rows = source.execute(f'SELECT * FROM "{table}"').fetchall()
                except sqlite3.OperationalError as exc:
                    if "no such table" in str(exc).lower():
                        continue
                    raise

                if not rows:
                    counts[table] = (0, 0)
                    continue

                source_columns = rows[0].keys()
                target_columns = {
                    row["column_name"]
                    for row in target.execute(
                        """
                        SELECT column_name
                        FROM information_schema.columns
                        WHERE table_schema=current_schema() AND table_name=?
                        """,
                        (table,),
                    ).fetchall()
                }
                missing = set(source_columns) - target_columns
                if missing:
                    raise RuntimeError(
                        f"Target table {table} is missing columns: "
                        + ", ".join(sorted(missing))
                    )

                columns = list(source_columns)
                placeholders = ",".join("?" for _ in columns)
                quoted_columns = ",".join(f'"{column}"' for column in columns)
                statement = (
                    f'INSERT INTO "{table}" ({quoted_columns}) '
                    f"VALUES ({placeholders}) ON CONFLICT DO NOTHING"
                )
                inserted = 0
                skipped = 0
                for row in rows:
                    values = dict(row)
                    if table in ("posts", "suggested_posts"):
                        values["image_path"] = migrate_image(
                            values.get("image_path"),
                            source_outputs,
                            render_url,
                            token,
                        )
                    result = target.execute(
                        statement,
                        tuple(values[column] for column in columns),
                    )
                    if result.rowcount == 1:
                        inserted += 1
                    else:
                        skipped += 1
                counts[table] = (inserted, skipped)

            for table in ("trends", "posts", "suggested_posts", "activity", "trend_history"):
                target.raw.execute(
                    f"""
                    SELECT setval(
                        pg_get_serial_sequence('{table}', 'id'),
                        COALESCE(MAX(id), 1),
                        MAX(id) IS NOT NULL
                    )
                    FROM "{table}"
                    """
                )

        for table, (inserted, skipped) in counts.items():
            print(f"{table}: inserted {inserted}; existing records left unchanged {skipped}")
        print("Migration finished. SQLite source records were not modified.")
    finally:
        source.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Copy existing TrendPilot SQLite records to PostgreSQL without overwriting rows."
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=Path("data") / "trendpilot.db",
        help="Path to the local SQLite database (default: data/trendpilot.db).",
    )
    arguments = parser.parse_args()
    try:
        migrate(arguments.source)
    except Exception as exc:
        print(f"Migration failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
