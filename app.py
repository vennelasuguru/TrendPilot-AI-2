
from __future__ import annotations

import os
import json
import time
import sqlite3
import threading
import uuid
import requests
import hmac
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from dotenv import load_dotenv
from apscheduler.schedulers.background import BackgroundScheduler
from post_utils import (
    deduplicate_caption_hashtags,
    hashtags_in_caption,
    normalize_hashtags,
)

load_dotenv()

# --------------------------------------------------
# WINDOWS-COMPATIBLE PATHS
# --------------------------------------------------

BASE = Path(__file__).resolve().parent
IS_VERCEL = os.getenv("VERCEL") == "1"
PERSISTENT_DATA_DIR = os.getenv("TRENDPILOT_DATA_DIR", "").strip()
if PERSISTENT_DATA_DIR:
    DATA = Path(PERSISTENT_DATA_DIR).expanduser()
    OUTPUTS = DATA / "outputs"
elif IS_VERCEL:
    DATA = Path("/tmp/trendpilot-data")
    OUTPUTS = Path("/tmp/trendpilot-outputs")
else:
    DATA = BASE / "data"
    OUTPUTS = BASE / "outputs"
STATIC = BASE / "static"
DATA.mkdir(parents=True, exist_ok=True)
OUTPUTS.mkdir(parents=True, exist_ok=True)

# imagegen.py reads OUTPUTS_DIR during import.
os.environ["OUTPUTS_DIR"] = str(OUTPUTS)

TZ = ZoneInfo(os.getenv("TIMEZONE", "Asia/Kolkata"))
DB = DATA / "trendpilot.db"
LOCK_FILE = DATA / "autopilot.lock"

from trends import discover_trends
from content import generate_post
from imagegen import create_post_image, persist_image
from publisher import publish_post, publishing_status


# --------------------------------------------------
# APP CONFIGURATION
# --------------------------------------------------

app = FastAPI(title="TrendPilot AI 2.0")
scheduler = BackgroundScheduler(timezone=TZ)

_thread_lock = threading.Lock()

AUTO_PUBLISH = os.getenv(
    "AUTO_PUBLISH", "false"
).lower() in ("1", "true", "yes", "on")
SCHEDULER_ENABLED = os.getenv(
    "SCHEDULER_ENABLED", "true"
).lower() in ("1", "true", "yes", "on")
MEDIA_MIGRATION_TOKEN = os.getenv("MEDIA_MIGRATION_TOKEN", "")

DAILY_TARGET = max(15, int(os.getenv("DAILY_POST_TARGET", "15")))
MAX_GENERATION_ATTEMPTS = max(
    DAILY_TARGET * 5,
    int(os.getenv("MAX_GENERATION_ATTEMPTS", str(DAILY_TARGET * 5)))
)
DAILY_GENERATION_TIME = os.getenv("DAILY_GENERATION_TIME", "08:00").strip()
try:
    DAILY_GENERATION_HOUR, DAILY_GENERATION_MINUTE = (
        int(part) for part in DAILY_GENERATION_TIME.split(":", 1)
    )
    if not (0 <= DAILY_GENERATION_HOUR <= 23 and 0 <= DAILY_GENERATION_MINUTE <= 59):
        raise ValueError
except ValueError as exc:
    raise RuntimeError("DAILY_GENERATION_TIME must use 24-hour HH:MM format.") from exc


def now():
    return datetime.now(TZ)


# --------------------------------------------------
# SQLITE CONNECTION AND MULTI-PROCESS SAFETY
# --------------------------------------------------

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
USE_POSTGRES = DATABASE_URL.startswith(("postgres://", "postgresql://"))


class PostgresConnection:
    """Small DB-API compatibility layer for the app's SQLite-style queries."""
    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql, params=()):
        sql = sql.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
        sql = sql.replace("?", "%s")
        if sql.lstrip().upper().startswith("PRAGMA "):
            return self.raw.cursor()
        return self.raw.execute(sql, params)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.raw.commit()
            else:
                self.raw.rollback()
        finally:
            self.raw.close()
        return False


class SQLiteConnection(sqlite3.Connection):
    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


def connect():
    if USE_POSTGRES:
        import psycopg
        from psycopg.rows import dict_row
        url = DATABASE_URL.replace("postgres://", "postgresql://", 1)
        raw = psycopg.connect(url, connect_timeout=15, row_factory=dict_row)
        return PostgresConnection(raw)

    c = sqlite3.connect(
        str(DB),
        timeout=60,
        isolation_level="DEFERRED",
        factory=SQLiteConnection,
    )
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=60000")
    c.execute("PRAGMA foreign_keys=ON")
    return c


def init_db():
    with connect() as c:
        if not USE_POSTGRES:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")

        c.execute("""
            CREATE TABLE IF NOT EXISTS trends(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                topic TEXT UNIQUE,
                source TEXT,
                url TEXT,
                score INTEGER DEFAULT 50,
                discovered_at TEXT
            )
        """)

        c.execute("""
            CREATE TABLE IF NOT EXISTS posts(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trend_id INTEGER,
                topic TEXT,
                caption TEXT,
                hashtags TEXT,
                image_path TEXT,
                scheduled_at TEXT,
                status TEXT DEFAULT 'scheduled',
                instagram_id TEXT,
                error TEXT,
                created_at TEXT,
                published_at TEXT
            )
        """)

        c.execute("""
            CREATE TABLE IF NOT EXISTS activity(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event TEXT,
                detail TEXT,
                created_at TEXT
            )
        """)

        c.execute("""
            CREATE TABLE IF NOT EXISTS trend_history(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                topic TEXT,
                source TEXT,
                url TEXT,
                category TEXT,
                popularity INTEGER DEFAULT 50,
                discovered_at TEXT,
                processed INTEGER DEFAULT 0
            )
        """)

        c.execute("""
            CREATE TABLE IF NOT EXISTS automation_state(
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TEXT
            )
        """)

        c.execute("""
            CREATE TABLE IF NOT EXISTS daily_generation_runs(
                run_date TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                run_token TEXT NOT NULL,
                started_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT,
                generated_count INTEGER NOT NULL DEFAULT 0,
                error TEXT
            )
        """)

        def ensure_column(table, column, definition):
            if USE_POSTGRES:
                c.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {definition}")
                return
            columns = {r["name"] for r in c.execute(f"PRAGMA table_info({table})").fetchall()}
            if column not in columns:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

        ensure_column("trends", "category", "TEXT")
        ensure_column("trends", "hashtags", "TEXT")
        ensure_column("trends", "processed", "INTEGER DEFAULT 0")
        ensure_column("trend_history", "hashtags", "TEXT")
        ensure_column("posts", "recommended_at", "TEXT")
        ensure_column("posts", "generation_attempt", "INTEGER DEFAULT 0")
        ensure_column("posts", "source_url", "TEXT")


def log(event, detail=""):
    try:
        with connect() as c:
            c.execute(
                """
                INSERT INTO activity(event,detail,created_at)
                VALUES(?,?,?)
                """,
                (event, str(detail)[:1000], now().isoformat())
            )
    except Exception as exc:
        print(f"Activity logging failed: {exc}")


def acquire_process_lock():
    """
    Exclusive lock across Windows/Linux processes.
    Prevents multiple workers generating duplicate daily posts.
    """
    if not _thread_lock.acquire(blocking=False):
        return False

    try:
        for attempt in range(2):
            try:
                fd = os.open(
                    str(LOCK_FILE),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY
                )
                with os.fdopen(fd, "w") as f:
                    f.write(str(os.getpid()))
                return True

            except FileExistsError:
                try:
                    age = time.time() - LOCK_FILE.stat().st_mtime

                    # Recover a stale lock after a crashed process.
                    if age > 12 * 60 * 60:
                        LOCK_FILE.unlink(missing_ok=True)
                        continue

                except FileNotFoundError:
                    continue

                _thread_lock.release()
                return False

        _thread_lock.release()
        return False

    except Exception:
        if _thread_lock.locked():
            _thread_lock.release()
        raise


def release_process_lock():
    try:
        LOCK_FILE.unlink(missing_ok=True)
    except OSError as exc:
        print(f"Lock cleanup warning: {exc}")
    finally:
        if _thread_lock.locked():
            _thread_lock.release()


# --------------------------------------------------
# TREND DISCOVERY
# --------------------------------------------------

def discover_and_store():
    found = discover_trends()

    if not isinstance(found, list):
        raise RuntimeError("Trend discovery returned invalid data.")

    with connect() as c:
        for t in found:
            topic = str(t.get("topic", "")).strip()

            if not topic:
                continue

            c.execute(
                """
                INSERT INTO trends(
                    topic,source,url,score,discovered_at,category,hashtags
                )
                VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(topic) DO UPDATE SET
                    score=excluded.score,
                    source=excluded.source,
                    url=excluded.url,
                    category=COALESCE(excluded.category,category),
                    hashtags=COALESCE(excluded.hashtags,hashtags)
                """,
                (
                    topic,
                    t.get("source", ""),
                    t.get("url", ""),
                    int(t.get("score", 50)),
                    now().isoformat(),
                    t.get("category", "Trending"),
                    json.dumps(t.get("hashtags", []))
                )
            )

            c.execute(
                """
                INSERT INTO trend_history(
                    topic,source,url,category,popularity,discovered_at,processed,hashtags
                )
                VALUES(?,?,?,?,?,?,0,?)
                """,
                (
                    topic,
                    t.get("source", ""),
                    t.get("url", ""),
                    t.get("category", "Trending"),
                    int(t.get("score", 50)),
                    now().isoformat(),
                    json.dumps(t.get("hashtags", []))
                )
            )

        c.execute(
            """
            INSERT INTO automation_state(key,value,updated_at)
            VALUES(?,?,?)
            ON CONFLICT(key) DO UPDATE SET
                value=excluded.value,
                updated_at=excluded.updated_at
            """,
            ("trend_last_refresh", now().isoformat(), now().isoformat())
        )

    log("trend_discovery", f"{len(found)} topics refreshed")
    return found


def claim_daily_generation_run(run_date):
    token = uuid.uuid4().hex
    timestamp = now().isoformat()
    with connect() as c:
        inserted = c.execute(
            """
            INSERT INTO daily_generation_runs(
                run_date,status,run_token,started_at,updated_at,generated_count
            )
            VALUES(?,'running',?,?,?,0)
            ON CONFLICT(run_date) DO NOTHING
            """,
            (run_date, token, timestamp, timestamp),
        )
        if inserted.rowcount == 1:
            return token

        existing = c.execute(
            "SELECT status,run_token,updated_at FROM daily_generation_runs WHERE run_date=?",
            (run_date,),
        ).fetchone()
        if not existing or existing["status"] == "complete":
            return None

        stale = False
        if existing["status"] == "running":
            try:
                updated_at = datetime.fromisoformat(existing["updated_at"])
                if updated_at.tzinfo is None:
                    updated_at = updated_at.replace(tzinfo=TZ)
                stale = now() - updated_at.astimezone(TZ) > timedelta(minutes=30)
            except (TypeError, ValueError):
                stale = True
            if not stale:
                return None

        if existing["status"] not in ("running", "incomplete", "failed"):
            return None

        claimed = c.execute(
            """
            UPDATE daily_generation_runs
            SET status='running',run_token=?,started_at=?,updated_at=?,
                completed_at=NULL,error=NULL
            WHERE run_date=? AND run_token=? AND updated_at=?
            """,
            (
                token, timestamp, timestamp, run_date,
                existing["run_token"], existing["updated_at"],
            ),
        )
        return token if claimed.rowcount == 1 else None


def update_daily_generation_run(run_date, token, status, generated_count, error=None):
    timestamp = now().isoformat()
    with connect() as c:
        result = c.execute(
            """
            UPDATE daily_generation_runs
            SET status=?,updated_at=?,completed_at=?,generated_count=?,error=?
            WHERE run_date=? AND run_token=? AND status='running'
            """,
            (
                status, timestamp,
                timestamp if status in ("complete", "incomplete", "failed") else None,
                generated_count, str(error)[:1000] if error else None,
                run_date, token,
            ),
        )
    return result.rowcount == 1


def count_daily_generated(run_date):
    with connect() as c:
        row = c.execute(
            """
            SELECT COUNT(*) AS n
            FROM posts
            WHERE substr(created_at,1,10)=?
              AND caption IS NOT NULL AND TRIM(caption)!=''
              AND image_path IS NOT NULL AND TRIM(image_path)!=''
            """,
            (run_date,),
        ).fetchone()
    return int(row["n"])


def generate_draft_assets(topic, source, excluded_images=None, exclude_post_id=None):
    generated = generate_post(topic, source or "")
    if not isinstance(generated, dict):
        raise RuntimeError("AI returned invalid post content.")

    caption = deduplicate_caption_hashtags(
        str(generated.get("caption", "")).strip()
    )
    hashtags = generated.get("hashtags", [])
    image_prompt = str(generated.get("image_prompt", "")).strip()
    if not caption or not image_prompt:
        raise RuntimeError("AI returned incomplete post content.")
    if not isinstance(hashtags, list) or not hashtags:
        raise RuntimeError("AI returned no hashtags.")
    hashtags = normalize_hashtags(hashtags)
    if not hashtags:
        raise RuntimeError("AI returned no valid hashtags.")

    with connect() as c:
        if exclude_post_id is None:
            duplicate = c.execute(
                """
                SELECT id FROM posts
                WHERE LOWER(TRIM(caption))=LOWER(TRIM(?))
                LIMIT 1
                """,
                (caption,),
            ).fetchone()
        else:
            duplicate = c.execute(
                """
                SELECT id FROM posts
                WHERE LOWER(TRIM(caption))=LOWER(TRIM(?)) AND id!=?
                LIMIT 1
                """,
                (caption, exclude_post_id),
            ).fetchone()
    if duplicate:
        raise RuntimeError("AI returned a caption already used by another post.")

    image = create_post_image(
        image_prompt,
        topic,
        excluded_images=excluded_images or set(),
    )
    if not image:
        raise RuntimeError("Image generation returned no image.")

    image = str(image)
    if image.startswith("http://"):
        raise RuntimeError("Generated image URL must use HTTPS.")
    if image.startswith("https://"):
        image = persist_image(image)
    if not Path(image).is_file():
        raise RuntimeError("Generated image file does not exist.")

    included = hashtags_in_caption(caption)
    hashtags = [tag for tag in hashtags if tag.casefold() not in included]
    return {
        "caption": caption,
        "hashtags": hashtags,
        "image_path": f"/media/{Path(image).name}",
    }


# --------------------------------------------------
# AUTOMATIC SCHEDULING
# --------------------------------------------------

def next_schedule_slots(count):
    slots = []
    current = now()
    windows = {
        0: [(14, 16), (19, 21)],  # Monday
        1: [(13, 19)],             # Tuesday
        2: [(12, 14), (18, 21)],  # Wednesday
        3: [(7, 9), (12, 14)],    # Thursday
        4: [(17, 21)],             # Friday
        5: [(17, 21)],             # Saturday
        6: [(17, 21)],             # Sunday
    }

    with connect() as c:
        rows = c.execute("""
            SELECT scheduled_at, recommended_at
            FROM posts
            WHERE status IN (
                'scheduled','pending_approval','approved','publishing','published'
            )
        """).fetchall()

    used = set()
    for row in rows:
        for key in ("scheduled_at", "recommended_at"):
            value = row[key] if key in row.keys() else None
            if value:
                used.add(str(value).strip())

    for day_offset in range(0, 21):
        day = (current + timedelta(days=day_offset)).date()
        for start_hour, end_hour in windows[day.weekday()]:
            for hour in range(start_hour, end_hour):
                for minute in (0, 30):
                    dt = datetime(
                        day.year, day.month, day.day,
                        hour, minute, tzinfo=TZ
                    )
                    if dt <= current + timedelta(minutes=10):
                        continue
                    iso = dt.isoformat()
                    if iso in used:
                        continue
                    slots.append(dt)
                    used.add(iso)
                    if len(slots) >= count:
                        return slots

    return slots


# --------------------------------------------------
# DAILY SUCCESSFUL POST GENERATION
# --------------------------------------------------

def autopilot():
    if not acquire_process_lock():
        log("autopilot", "Another process is already running.")
        return

    run_date = now().date().isoformat()
    run_token = None
    created = 0
    failed = 0
    attempts = 0

    try:
        run_token = claim_daily_generation_run(run_date)
        if not run_token:
            log("autopilot_skipped", f"Daily generation for {run_date} is already complete or running.")
            return

        log(
            "autopilot_started",
            f"Daily draft run started for {run_date}; target={DAILY_TARGET}."
        )

        try:
            discover_and_store()
        except Exception as exc:
            log("trend_discovery_error", str(exc))

        recent_after = (now() - timedelta(hours=48)).isoformat()
        with connect() as c:
            existing = c.execute(
                """
                SELECT COUNT(*) AS n
                FROM posts
                WHERE substr(created_at,1,10)=?
                  AND caption IS NOT NULL
                  AND TRIM(caption)!=''
                  AND image_path IS NOT NULL
                  AND TRIM(image_path)!=''
                """,
                (run_date,)
            ).fetchone()["n"]

            trends = [dict(row) for row in c.execute("""
                SELECT *
                FROM trends
                WHERE discovered_at>=?
                ORDER BY score DESC, discovered_at DESC
                LIMIT 150
            """, (recent_after,)).fetchall()]

            existing_rows = c.execute(
                "SELECT topic,caption,image_path FROM posts"
            ).fetchall()

        existing_topics = {
            str(row["topic"] or "").strip().casefold()
            for row in existing_rows
            if str(row["topic"] or "").strip()
        }
        existing_images = {
            str(row["image_path"] or "").strip()
            for row in existing_rows
            if str(row["image_path"] or "").strip()
        }

        needed = max(0, DAILY_TARGET - existing)

        if needed == 0:
            update_daily_generation_run(run_date, run_token, "complete", 0)
            log("autopilot", "Daily generation target already met.")
            return

        candidates = []
        seen_topics = set(existing_topics)
        for trend in trends:
            topic = str(trend["topic"] or "").strip()
            key = topic.casefold()
            if not topic or key in seen_topics:
                continue
            seen_topics.add(key)
            candidates.append(trend)

        evergreen_ideas = [
            "Simple content planning tips for small businesses",
            "A practical guide to building a consistent brand voice",
            "How creators can turn audience questions into useful posts",
            "Ways to make product photography feel more authentic",
            "A beginner-friendly guide to Instagram content calendars",
            "How to write useful captions without sounding salesy",
            "Simple techniques for stronger visual storytelling",
            "How small teams can plan a week of social content",
            "Ideas for showcasing the people behind a small business",
            "A checklist for creating accessible social media posts",
            "How to repurpose one idea into several useful posts",
            "Tips for choosing a clear visual style for a brand",
            "Ways to invite meaningful audience conversation",
            "A practical guide to behind-the-scenes content",
            "How creators can organize ideas before content day",
            "Simple ways to explain a product's everyday benefits",
            "How to create educational posts from common questions",
            "Tips for keeping social media content clear and readable",
            "A guide to planning seasonal content responsibly",
            "How to make a useful social media post more memorable",
        ]
        edition = now().strftime("%B %d, %Y")
        for idea in evergreen_ideas:
            topic = f"Creator idea: {idea} ({edition})"
            key = topic.casefold()
            if key not in seen_topics:
                seen_topics.add(key)
                candidates.append({
                    "id": None,
                    "topic": topic,
                    "source": "Evergreen content idea",
                    "url": "",
                })

        for trend in candidates:
            if created >= needed or attempts >= MAX_GENERATION_ATTEMPTS:
                break
            attempts += 1
            update_daily_generation_run(run_date, run_token, "running", created)

            try:
                topic = str(trend["topic"]).strip()
                draft = generate_draft_assets(
                    topic,
                    trend.get("source", ""),
                    excluded_images=existing_images,
                )

                with connect() as c:
                    c.execute(
                        """
                        INSERT INTO posts(
                            trend_id,
                            topic,
                            caption,
                            hashtags,
                            image_path,
                            source_url,
                            scheduled_at,
                            status,
                            created_at,
                            recommended_at,
                            generation_attempt
                        )
                        VALUES(?,?,?,?,?, ?,NULL,?,?,NULL,?)
                        """,
                        (
                            trend.get("id"),
                            topic,
                            draft["caption"],
                            json.dumps(draft["hashtags"]),
                            draft["image_path"],
                            trend.get("url"),
                            "pending_approval",
                            now().isoformat(),
                            attempts
                        )
                    )

                created += 1
                existing_topics.add(topic.casefold())
                existing_images.add(draft["image_path"])

                if trend.get("id"):
                    with connect() as c:
                        c.execute(
                            "UPDATE trends SET processed=1 WHERE id=?",
                            (trend["id"],)
                        )
                        c.execute(
                            """
                            UPDATE trend_history SET processed=1
                            WHERE topic=? AND processed=0
                            """,
                            (topic,)
                        )

                update_daily_generation_run(run_date, run_token, "running", created)

                log(
                    "autopilot_post_created",
                    f"Post {created}/{needed}: {topic}"
                )

            except Exception as exc:
                failed += 1

                log(
                    "autopilot_post_error",
                    f"Attempt {attempts}/{MAX_GENERATION_ATTEMPTS}: {exc}"
                )

        complete = existing + created >= DAILY_TARGET
        run_status = "complete" if complete else "incomplete"
        update_daily_generation_run(
            run_date,
            run_token,
            run_status,
            created,
            None if complete else f"Generated {existing + created} of {DAILY_TARGET} drafts.",
        )
        log(
            "autopilot_completed",
            (
                f"Created={created}, failed={failed}, "
                f"attempts={attempts}, target={DAILY_TARGET}"
            )
        )

        if not complete:
            log(
                "daily_target_incomplete",
                f"Generated {existing + created}/{DAILY_TARGET} drafts. A later recovery run can retry."
            )

    except Exception as exc:
        if run_token:
            try:
                update_daily_generation_run(run_date, run_token, "failed", created, exc)
            except Exception as update_error:
                log("daily_run_state_error", str(update_error))
        log("autopilot_error", str(exc))

    finally:
        release_process_lock()


# --------------------------------------------------
# APPROVED POSTS SCHEDULED PUBLISHING
# --------------------------------------------------

def publish_due():
    # AUTO_PUBLISH only controls approved scheduled posts.
    # It NEVER permits publishing pending-approval posts.
    if not AUTO_PUBLISH:
        return

    current = now()

    with connect() as c:
        rows = c.execute(
            """
            SELECT *
            FROM posts
            WHERE status IN ('approved','scheduled')
              AND scheduled_at IS NOT NULL
            ORDER BY scheduled_at ASC
            """
        ).fetchall()

    for row in rows:
        try:
            scheduled = datetime.fromisoformat(
                row["scheduled_at"]
            )

            if scheduled.tzinfo is None:
                scheduled = scheduled.replace(tzinfo=TZ)

            if scheduled > current:
                continue

            # Atomic claim prevents duplicate publishing
            # across multiple processes.
            with connect() as c:
                updated = c.execute(
                    """
                    UPDATE posts
                    SET status='publishing',error=NULL
                    WHERE id=? AND status IN ('approved','scheduled')
                    """,
                    (row["id"],)
                )

                if updated.rowcount != 1:
                    continue

            try:
                result = publish_post(dict(row))

                with connect() as c:
                    c.execute(
                        """
                        UPDATE posts
                        SET status='published',
                            instagram_id=?,
                            published_at=?,
                            error=NULL
                        WHERE id=? AND status='publishing'
                        """,
                        (
                            result.get("instagram_id"),
                            now().isoformat(),
                            row["id"]
                        )
                    )

                log(
                    "scheduled_published",
                    f"Instagram post #{row['id']}"
                )

            except Exception as exc:
                with connect() as c:
                    c.execute(
                        """
                        UPDATE posts
                        SET status='failed',error=?
                        WHERE id=? AND status='publishing'
                        """,
                        (str(exc)[:1000], row["id"])
                    )

                log(
                    "publish_error",
                    f"Post #{row['id']}: {exc}"
                )

        except Exception as exc:
            log(
                "publisher_error",
                f"Post #{row['id']}: {exc}"
            )


# --------------------------------------------------
# POST SERIALIZATION
# --------------------------------------------------

def post_json(row, preserve_content=False):
    d = dict(row)

    try:
        tags = json.loads(
            d.get("hashtags") or "[]"
        )
    except (ValueError, TypeError):
        tags = []

    if preserve_content:
        d["hashtags"] = tags if isinstance(tags, list) else []
    else:
        d["caption"] = deduplicate_caption_hashtags(d.get("caption") or "")
        included = hashtags_in_caption(d["caption"])
        d["hashtags"] = [
            tag
            for tag in normalize_hashtags(tags)
            if tag.casefold() not in included
        ]

    image_path = str(d.get("image_path") or "").strip()

    if image_path.startswith(("https://", "http://")):
        d["image_url"] = image_path
    elif image_path.startswith("/media/"):
        d["image_url"] = image_path
    elif image_path:
        d["image_url"] = f"/media/{Path(image_path).name}"
    else:
        d["image_url"] = None

    return d


# --------------------------------------------------
# STARTUP AND SHUTDOWN
# --------------------------------------------------

@app.on_event("startup")
def startup():
    init_db()

    if SCHEDULER_ENABLED and not scheduler.running:
        scheduler.add_job(
            autopilot,
            "cron",
            hour=DAILY_GENERATION_HOUR,
            minute=DAILY_GENERATION_MINUTE,
            id="daily_autopilot",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600
        )

        scheduler.add_job(
            discover_and_store,
            "interval",
            minutes=10,
            id="trend_discovery",
            replace_existing=True,
            max_instances=1,
            coalesce=True
        )

        scheduler.add_job(
            publish_due,
            "interval",
            seconds=45,
            id="publisher",
            replace_existing=True,
            max_instances=1,
            coalesce=True
        )

        scheduler.start()

    if SCHEDULER_ENABLED:
        log(
            "scheduler_started",
            f"Daily draft generation configured for {DAILY_GENERATION_TIME} {TZ}; target={DAILY_TARGET}."
        )
    else:
        log("scheduler_disabled", "Background jobs are disabled by SCHEDULER_ENABLED.")

    run_date = now().date().isoformat()
    scheduled_time = now().replace(
        hour=DAILY_GENERATION_HOUR,
        minute=DAILY_GENERATION_MINUTE,
        second=0,
        microsecond=0,
    )
    count = count_daily_generated(run_date)

    if SCHEDULER_ENABLED and now() >= scheduled_time and count < DAILY_TARGET:
        threading.Thread(
            target=autopilot,
            daemon=True
        ).start()


@app.on_event("shutdown")
def shutdown():
    if scheduler.running:
        scheduler.shutdown(wait=False)


# --------------------------------------------------
# STATIC FILES AND HOME
# --------------------------------------------------

app.mount(
    "/static",
    StaticFiles(directory=STATIC, check_dir=False),
    name="static"
)


@app.get("/", response_class=HTMLResponse)
def home():
    index = STATIC / "index.html"

    if not index.is_file():
        raise HTTPException(404, "Dashboard index.html not found.")

    return index.read_text(encoding="utf-8")


@app.get("/media/{filename}")
def media(filename: str):
    # Prevent path traversal.
    if Path(filename).name != filename:
        raise HTTPException(404)

    path = (OUTPUTS / filename).resolve()

    if path.parent != OUTPUTS.resolve() or not path.is_file():
        raise HTTPException(404)

    return FileResponse(path)


@app.put("/api/admin/media/{filename}")
async def upload_migration_media(filename: str, request: Request):
    if not MEDIA_MIGRATION_TOKEN:
        raise HTTPException(404, "Media migration is not enabled.")
    if not hmac.compare_digest(
        request.headers.get("Authorization", ""),
        f"Bearer {MEDIA_MIGRATION_TOKEN}",
    ):
        raise HTTPException(401, "Invalid media migration token.")
    if Path(filename).name != filename or filename in ("", ".", ".."):
        raise HTTPException(422, "Invalid media filename.")

    content_type = request.headers.get("Content-Type", "").split(";", 1)[0].lower()
    signatures = {
        "image/jpeg": lambda data: data.startswith(b"\xff\xd8\xff"),
        "image/png": lambda data: data.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/webp": lambda data: (
            len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
        ),
    }
    if content_type not in signatures:
        raise HTTPException(415, "Only JPEG, PNG, and WebP images are supported.")

    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 20 * 1024 * 1024:
            raise HTTPException(413, "Image exceeds the 20 MB limit.")
    if not signatures[content_type](body):
        raise HTTPException(415, "Uploaded data is not a valid supported image.")

    path = OUTPUTS / filename
    created = False
    try:
        with path.open("xb") as image_file:
            created = True
            image_file.write(body)
    except FileExistsError:
        if path.read_bytes() != body:
            raise HTTPException(409, "A different image already uses this filename.")
    except OSError:
        if created:
            path.unlink(missing_ok=True)
        raise
    return {"ok": True, "image_url": f"/media/{filename}"}


# --------------------------------------------------
# HEALTH API
# --------------------------------------------------

@app.get("/api/health")
def health():
    return {
        "ok": True,
        "app": "TrendPilot AI 2.0",
        "database": "postgresql" if USE_POSTGRES else "sqlite",
        "time": now().isoformat(),
        "timezone": str(TZ),
        "publishing": publishing_status(),
        "daily_target": DAILY_TARGET,
        "auto_publish": AUTO_PUBLISH
    }


# --------------------------------------------------
# DASHBOARD API
# --------------------------------------------------

@app.get("/api/dashboard")
def dashboard():
    with connect() as c:
        posts = c.execute(
            """
            SELECT *
            FROM posts
            ORDER BY created_at DESC
            LIMIT 100
            """
        ).fetchall()

        trends = c.execute(
            """
            SELECT *
            FROM trends
            ORDER BY score DESC, discovered_at DESC
            LIMIT 30
            """
        ).fetchall()

        status_counts = {
            r["status"]: r["n"]
            for r in c.execute(
                """
                SELECT status,COUNT(*) n
                FROM posts
                GROUP BY status
                """
            )
        }
        counts = dict(status_counts)
        counts["total"] = sum(status_counts.values())
        counts["scheduled"] = (
            status_counts.get("approved", 0)
            + status_counts.get("scheduled", 0)
        )
        counts["approved"] = status_counts.get("approved", 0)
        counts["published"] = status_counts.get("published", 0)
        counts["rejected"] = status_counts.get("rejected", 0)

        activity = c.execute(
            """
            SELECT *
            FROM activity
            ORDER BY id DESC
            LIMIT 8
            """
        ).fetchall()

        daily_count = c.execute(
            """
            SELECT COUNT(*) AS n
            FROM posts
            WHERE substr(created_at,1,10)=?
              AND caption IS NOT NULL
              AND TRIM(caption)!=''
              AND image_path IS NOT NULL
              AND TRIM(image_path)!=''
            """,
            (now().date().isoformat(),)
        ).fetchone()["n"]

        trend_refresh = c.execute(
            "SELECT value FROM automation_state WHERE key='trend_last_refresh'"
        ).fetchone()

        trend_refresh_at = (
            trend_refresh["value"] if trend_refresh else None
        )
        daily_run = c.execute(
            """
            SELECT status,started_at,completed_at,generated_count,error
            FROM daily_generation_runs
            WHERE run_date=?
            """,
            (now().date().isoformat(),),
        ).fetchone()

    return {
        "posts": [post_json(r) for r in posts],
        "trends": [dict(r) for r in trends],
        "counts": counts,
        "activity": [dict(r) for r in activity],
        "health": publishing_status(),
        "timezone": str(TZ),
        "daily_generated": daily_count,
        "daily_target": DAILY_TARGET,
        "daily_run": dict(daily_run) if daily_run else None,
        "trend_last_refresh": trend_refresh_at,
        "trend_discovery_status": (
            "active" if trend_refresh_at else "starting"
        )
    }


@app.get("/api/calendar/posts")
def calendar_posts(start: str, end: str):
    try:
        start_date = datetime.strptime(start, "%Y-%m-%d").date()
        end_date = datetime.strptime(end, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(422, "start and end must use YYYY-MM-DD format.")
    if end_date < start_date:
        raise HTTPException(422, "end must not be earlier than start.")
    if (end_date - start_date).days > 70:
        raise HTTPException(422, "Calendar range cannot exceed 71 days.")

    with connect() as c:
        rows = c.execute(
            """
            SELECT *
            FROM posts
            WHERE scheduled_at IS NOT NULL
              AND status IN ('approved','scheduled')
            ORDER BY scheduled_at ASC, id ASC
            """
        ).fetchall()

    posts = []
    for row in rows:
        try:
            scheduled = datetime.fromisoformat(row["scheduled_at"])
            if scheduled.tzinfo is None:
                scheduled = scheduled.replace(tzinfo=TZ)
            else:
                scheduled = scheduled.astimezone(TZ)
        except (TypeError, ValueError):
            log("calendar_invalid_schedule", f"Post #{row['id']} has invalid scheduled_at.")
            continue
        if start_date <= scheduled.date() <= end_date:
            post = post_json(row, preserve_content=True)
            post["scheduled_at"] = scheduled.isoformat()
            posts.append(post)

    return {"start": start, "end": end, "timezone": str(TZ), "posts": posts}


def _graph_get(path: str, params: dict):
    token = os.getenv("META_ACCESS_TOKEN", "")
    if not token:
        return None, "META_ACCESS_TOKEN is missing."
    version = os.getenv("META_API_VERSION", "v26.0")
    try:
        response = requests.get(
            f"https://graph.facebook.com/{version}/{path}",
            params={**params, "access_token": token},
            timeout=45,
        )
        data = response.json()
        if not response.ok:
            error = data.get("error", {})
            message = error.get("message") or response.text[:1000]
            code = error.get("code")
            return None, f"Instagram Graph API error {code or response.status_code}: {message}"
        return data, None
    except requests.RequestException as exc:
        return None, f"Instagram connection error: {exc}"


def _instagram_media(media_id: str, post_row=None):
    fields = "id,caption,media_type,media_url,thumbnail_url,permalink,timestamp,like_count,comments_count"
    media, media_error = _graph_get(media_id, {"fields": fields})
    if media_error:
        media = {}

    insights = {}
    unavailable = []
    data, error = _graph_get(
        f"{media_id}/insights",
        {"metric": "views,reach,shares,saved,total_interactions", "period": "lifetime"},
    )
    if error:
        unavailable.append({"metric": "views,reach,shares,saved,total_interactions", "reason": error})
    else:
        returned_metrics = set()
        for item in (data or {}).get("data", []):
            metric = item.get("name")
            returned_metrics.add(metric)
            values = [point.get("value") for point in item.get("values", [])]
            insights[metric] = values[-1] if values else None
        for metric in ("views", "reach", "shares", "saved", "total_interactions"):
            if metric not in returned_metrics:
                unavailable.append({"metric": metric, "reason": "This metric was not returned by Instagram."})

    if post_row is not None:
        local = post_json(post_row)
        image_url = media.get("media_url") or media.get("thumbnail_url") or local.get("image_url")
        caption = media.get("caption") if media.get("caption") is not None else local.get("caption")
        published_at = media.get("timestamp") or local.get("published_at")
        topic = local.get("topic")
        post_id = local.get("id")
    else:
        image_url = media.get("media_url") or media.get("thumbnail_url")
        caption = media.get("caption")
        published_at = media.get("timestamp")
        topic = None
        post_id = None

    return {
        "post_id": post_id,
        "topic": topic,
        "instagram_id": media_id,
        "caption": caption,
        "published_at": published_at,
        "image_url": image_url,
        "permalink": media.get("permalink"),
        "likes": media.get("like_count"),
        "comments": media.get("comments_count"),
        "insights": insights,
        "unavailable": unavailable,
        "api_error": media_error,
    }


@app.get("/api/instagram/insights")
def instagram_insights(days: int = 30):
    token = os.getenv("META_ACCESS_TOKEN", "")
    ig_user_id = os.getenv("IG_USER_ID", "")
    if not token or not ig_user_id:
        return {
            "connected": False,
            "reason": "Instagram access token or Instagram User ID is not configured.",
            "missing": {
                "access_token": not bool(token),
                "instagram_user_id": not bool(ig_user_id),
            },
            "account": None,
            "metrics": {},
            "published_posts": [],
            "refreshed_at": now().isoformat(),
            "unavailable": [],
        }

    account, account_error = _graph_get(
        ig_user_id,
        {"fields": "id,username,name,profile_picture_url,followers_count,follows_count,media_count"},
    )
    if account_error:
        account = None

    end = datetime.now(TZ)
    start = end - timedelta(days=max(1, min(days, 90)))
    account_insights = {}
    unavailable = []
    for metric in ("views", "reach", "accounts_engaged", "total_followers", "profile_views", "impressions"):
        data, error = _graph_get(
            f"{ig_user_id}/insights",
            {
                "metric": metric,
                "period": "day",
                "since": int(start.timestamp()),
                "until": int(end.timestamp()),
            },
        )
        if error:
            unavailable.append({"metric": metric, "reason": error})
            continue
        series = []
        for item in (data or {}).get("data", []):
            for point in item.get("values", []):
                series.append({
                    "date": point.get("end_time"),
                    "value": point.get("value"),
                })
        account_insights[metric] = series

    with connect() as c:
        rows = c.execute(
            """
            SELECT *
            FROM posts
            WHERE status='published' AND instagram_id IS NOT NULL AND TRIM(instagram_id)!=''
            ORDER BY published_at DESC, id DESC
            LIMIT 30
            """
        ).fetchall()

    published_posts = [
        _instagram_media(str(row["instagram_id"]), row)
        for row in rows
    ]

    return {
        "connected": True,
        "reason": account_error,
        "account": account,
        "metrics": account_insights,
        "published_posts": published_posts,
        "refreshed_at": now().isoformat(),
        "unavailable": unavailable,
        "requested_days": max(1, min(days, 90)),
        "health": publishing_status(),
    }


@app.get("/api/instagram/posts/{post_id}")
def instagram_post_insights(post_id: int):
    with connect() as c:
        row = c.execute(
            """
            SELECT *
            FROM posts
            WHERE id=? AND status='published' AND instagram_id IS NOT NULL
            """,
            (post_id,),
        ).fetchone()

    if not row:
        raise HTTPException(404, "Published Instagram post not found.")

    return _instagram_media(str(row["instagram_id"]), row)


# --------------------------------------------------
# MANUAL AUTOPILOT TRIGGER
# --------------------------------------------------

def generate_extra_post_worker():
    if not acquire_process_lock():
        log("extra_post", "Another generation process is running.")
        return
    try:
        discover_and_store()
        with connect() as c:
            trends = c.execute("""
                SELECT *
                FROM trends
                ORDER BY score DESC, discovered_at DESC
                LIMIT 100
            """).fetchall()
            existing_rows = c.execute(
                "SELECT topic,image_path FROM posts"
            ).fetchall()
        if not trends:
            raise RuntimeError("No trends available.")
        existing_topics = {
            str(row["topic"] or "").strip().casefold()
            for row in existing_rows
            if str(row["topic"] or "").strip()
        }
        existing_images = {
            str(row["image_path"] or "").strip()
            for row in existing_rows
            if str(row["image_path"] or "").strip()
        }
        last_error = None
        for attempt, trend in enumerate(
            trends[:MAX_GENERATION_ATTEMPTS], start=1
        ):
            try:
                topic = trend["topic"]
                if topic.strip().casefold() in existing_topics:
                    continue
                draft = generate_draft_assets(
                    topic,
                    trend["source"] or "",
                    excluded_images=existing_images,
                )
                with connect() as c:
                    c.execute(
                        """
                        INSERT INTO posts(
                            trend_id, topic, caption, hashtags,
                            image_path, source_url, scheduled_at, status, created_at
                        )
                        VALUES(?,?,?,?,?,?,NULL,?,?)
                        """,
                        (
                            trend["id"],
                            topic,
                            draft["caption"],
                            json.dumps(draft["hashtags"]),
                            draft["image_path"],
                            trend["url"],
                            "pending_approval",
                            now().isoformat()
                        )
                    )
                if trend["id"]:
                    with connect() as c:
                        c.execute(
                            "UPDATE trends SET processed=1 WHERE id=?",
                            (trend["id"],)
                        )
                log("extra_post_created", topic)
                return
            except Exception as exc:
                last_error = exc
                log("extra_post_attempt_error", str(exc))
        raise RuntimeError(
            f"Could not generate one extra post: {last_error}"
        )
    except Exception as exc:
        log("extra_post_error", str(exc))
    finally:
        release_process_lock()
@app.post("/api/posts/generate-extra")
def generate_extra_post():
    threading.Thread(
        target=generate_extra_post_worker,
        daemon=True
    ).start()
    return {
        "started": True,
        "message": "Generating one extra post."
    }



# --------------------------------------------------
# TREND REFRESH
# --------------------------------------------------

@app.post("/api/trends/refresh")
def refresh_trends():
    try:
        return {"trends": discover_and_store()}

    except Exception as exc:
        raise HTTPException(502, str(exc))


@app.patch("/api/posts/{post_id}")
def edit_post(post_id: int, payload: dict):
    with connect() as c:
        row = c.execute(
            "SELECT status,scheduled_at,caption,hashtags FROM posts WHERE id=?",
            (post_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Post not found.")
        if row["status"] != "pending_approval" or row["scheduled_at"]:
            raise HTTPException(409, "Only unscheduled pending drafts can be edited.")

        updates = {}
        if "topic" in payload:
            topic = str(payload["topic"] or "").strip()
            if not topic:
                raise HTTPException(422, "Topic cannot be empty.")
            updates["topic"] = topic
        if "caption" in payload:
            caption = deduplicate_caption_hashtags(
                str(payload["caption"] or "").strip()
            )
            if not caption:
                raise HTTPException(422, "Caption cannot be empty.")
            updates["caption"] = caption
        if "hashtags" in payload:
            hashtags = payload["hashtags"]
            if not isinstance(hashtags, list):
                raise HTTPException(422, "Hashtags must be a list.")
        if "caption" in payload or "hashtags" in payload:
            caption = updates.get(
                "caption",
                deduplicate_caption_hashtags(row["caption"] or ""),
            )
            if "hashtags" in payload:
                hashtag_values = payload["hashtags"]
            else:
                try:
                    hashtag_values = json.loads(row["hashtags"] or "[]")
                except (ValueError, TypeError):
                    hashtag_values = []
            included = hashtags_in_caption(caption)
            normalized = [
                tag
                for tag in normalize_hashtags(hashtag_values)
                if tag.casefold() not in included
            ]
            updates["caption"] = caption
            updates["hashtags"] = json.dumps(normalized)
        if not updates:
            raise HTTPException(422, "Provide at least one post field to update.")

        fields = ", ".join(f"{key}=?" for key in updates)
        updated = c.execute(
            f"""
            UPDATE posts SET {fields}
            WHERE id=? AND status='pending_approval' AND scheduled_at IS NULL
            """,
            (*updates.values(), post_id),
        )
        if updated.rowcount != 1:
            raise HTTPException(409, "Draft status changed before the edit was saved.")

    log("post_edited", f"Draft #{post_id} edited.")
    return {"ok": True, "status": "pending_approval"}


@app.post("/api/posts/{post_id}/regenerate")
def regenerate_post(post_id: int):
    with connect() as c:
        row = c.execute(
            """
            SELECT p.*,t.source AS trend_source
            FROM posts p
            LEFT JOIN trends t ON t.id=p.trend_id
            WHERE p.id=?
            """,
            (post_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Post not found.")
        if row["status"] != "pending_approval" or row["scheduled_at"]:
            raise HTTPException(409, "Only unscheduled pending drafts can be regenerated.")
        existing_images = {
            str(item["image_path"] or "").strip()
            for item in c.execute(
                "SELECT image_path FROM posts WHERE id!=?",
                (post_id,),
            ).fetchall()
            if str(item["image_path"] or "").strip()
        }

    try:
        draft = generate_draft_assets(
            row["topic"],
            row["trend_source"] or "Evergreen content idea",
            excluded_images=existing_images,
            exclude_post_id=post_id,
        )
        with connect() as c:
            updated = c.execute(
                """
                UPDATE posts
                SET caption=?,hashtags=?,image_path=?,error=NULL
                WHERE id=? AND status='pending_approval' AND scheduled_at IS NULL
                """,
                (
                    draft["caption"],
                    json.dumps(draft["hashtags"]),
                    draft["image_path"],
                    post_id,
                ),
            )
            if updated.rowcount != 1:
                raise HTTPException(409, "Draft status changed before regeneration completed.")
        log("post_regenerated", f"Draft #{post_id} regenerated.")
        return {"ok": True, "status": "pending_approval"}
    except HTTPException:
        raise
    except Exception as exc:
        with connect() as c:
            c.execute(
                "UPDATE posts SET error=? WHERE id=? AND status='pending_approval'",
                (str(exc)[:1000], post_id),
            )
        log("post_regenerate_error", f"Draft #{post_id}: {exc}")
        raise HTTPException(502, f"Could not regenerate this draft: {exc}")


# --------------------------------------------------
# APPROVE POST
# --------------------------------------------------

@app.post("/api/posts/{post_id}/approve")
def approve_post(post_id: int):
    def scheduled_result(scheduled_at):
        return {
            "ok": True,
            "status": "scheduled",
            "scheduled_at": scheduled_at,
            "message": "Draft approved and scheduled.",
        }

    def scheduling_error(message):
        with connect() as c:
            row = c.execute(
                "SELECT status,scheduled_at FROM posts WHERE id=?",
                (post_id,),
            ).fetchone()
            if row and row["scheduled_at"] and row["status"] in ("approved", "scheduled"):
                c.execute(
                    """
                    UPDATE posts SET status='scheduled',error=NULL
                    WHERE id=? AND status='approved' AND scheduled_at=?
                    """,
                    (post_id, row["scheduled_at"]),
                )
                return scheduled_result(row["scheduled_at"])
            c.execute(
                """
                UPDATE posts
                SET error=?
                WHERE id=? AND status IN ('pending_approval','approved')
                  AND scheduled_at IS NULL
                """,
                (message, post_id),
            )
        log("post_approval_schedule_error", f"Post #{post_id}: {message}")
        raise HTTPException(503, message)

    for _ in range(3):
        with connect() as c:
            row = c.execute(
                "SELECT status,scheduled_at FROM posts WHERE id=?",
                (post_id,),
            ).fetchone()

        if not row:
            raise HTTPException(404, "Post not found.")
        if row["status"] == "scheduled" and row["scheduled_at"]:
            return scheduled_result(row["scheduled_at"])
        if row["status"] not in ("pending_approval", "approved"):
            raise HTTPException(409, "Post is not pending approval.")
        if row["scheduled_at"]:
            with connect() as c:
                c.execute(
                    """
                    UPDATE posts SET status='scheduled',error=NULL
                    WHERE id=? AND status='approved' AND scheduled_at=?
                    """,
                    (post_id, row["scheduled_at"]),
                )
            return scheduled_result(row["scheduled_at"])

        slots = next_schedule_slots(1)
        if not slots:
            return scheduling_error(
                "No available schedule slots were found. Please retry approval later."
            )

        selected = slots[0].astimezone(TZ).isoformat()
        with connect() as c:
            overlap = c.execute(
                """
                SELECT id FROM posts
                WHERE id!=? AND status IN ('approved','scheduled','publishing')
                  AND scheduled_at=?
                LIMIT 1
                """,
                (post_id, selected),
            ).fetchone()
            if overlap:
                continue

            result = c.execute(
                """
                UPDATE posts
                SET status='scheduled',scheduled_at=?,recommended_at=?,error=NULL
                WHERE id=? AND status IN ('pending_approval','approved')
                  AND scheduled_at IS NULL
                """,
                (selected, selected, post_id),
            )
            if result.rowcount == 1:
                break
    else:
        return scheduling_error(
            "Could not reserve an available schedule slot. Please retry approval."
        )

    log("post_approved", f"Post #{post_id}")
    log("post_scheduled", f"Post #{post_id} scheduled for {selected}")
    return scheduled_result(selected)


# --------------------------------------------------
# REJECT POST
# --------------------------------------------------

@app.post("/api/posts/{post_id}/reject")
def reject_post(post_id: int):
    with connect() as c:
        result = c.execute(
            """
            UPDATE posts
            SET status='rejected',error=NULL
            WHERE id=? AND status IN ('pending_approval','approved','scheduled')
            """,
            (post_id,)
        )

        if result.rowcount != 1:
            exists = c.execute(
                "SELECT id FROM posts WHERE id=?",
                (post_id,)
            ).fetchone()

            if not exists:
                raise HTTPException(404, "Post not found.")

            raise HTTPException(
                409,
                "Post is not pending approval."
            )

    log("post_rejected", f"Post #{post_id}")

    return {
        "ok": True,
        "status": "rejected"
    }


# --------------------------------------------------
# EXPLICIT POST SCHEDULING
# --------------------------------------------------

@app.post("/api/posts/{post_id}/reschedule")
def reschedule(post_id: int, payload: dict):
    scheduled_at = str(payload.get("scheduled_at") or "").strip()
    if not scheduled_at:
        raise HTTPException(422, "scheduled_at is required.")

    try:
        selected = datetime.fromisoformat(scheduled_at)
    except ValueError:
        raise HTTPException(422, "Invalid scheduled_at date/time.")

    if selected.tzinfo is None:
        selected = selected.replace(tzinfo=TZ)
    else:
        selected = selected.astimezone(TZ)

    if selected <= now() + timedelta(minutes=5):
        raise HTTPException(422, "Scheduled time must be in the future.")

    with connect() as c:
        row = c.execute(
            "SELECT id,status FROM posts WHERE id=?",
            (post_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Post not found.")
        if row["status"] not in ("approved", "scheduled"):
            raise HTTPException(
                409,
                "Approve this post before scheduling it.",
            )

        overlap = c.execute(
            """
            SELECT id FROM posts
            WHERE id!=? AND status IN ('approved','scheduled','publishing')
              AND scheduled_at=? 
            LIMIT 1
            """,
            (post_id, selected.isoformat()),
        ).fetchone()
        if overlap:
            raise HTTPException(409, "This posting time is already in use.")

        c.execute(
            """
            UPDATE posts
            SET scheduled_at=?, recommended_at=?,
                status='scheduled', error=NULL
            WHERE id=? AND status IN ('approved','scheduled')
            """,
            (selected.isoformat(), selected.isoformat(), post_id),
        )

    log("post_scheduled", f"Post #{post_id} scheduled for {selected.isoformat()}")
    return {
        "ok": True,
        "status": "scheduled",
        "scheduled_at": selected.isoformat(),
        "message": "Post scheduled. It will publish only at the confirmed time.",
    }


# --------------------------------------------------
# POST NOW - IMMEDIATE INSTAGRAM PUBLISHING
# --------------------------------------------------

@app.post("/api/posts/{post_id}/publish-now")
def publish_now_immediately(post_id: int):
    with connect() as c:
        row = c.execute(
            "SELECT * FROM posts WHERE id=?",
            (post_id,)
        ).fetchone()

        if not row:
            raise HTTPException(404, "Post not found.")

        if row["status"] not in ("approved", "scheduled"):
            raise HTTPException(
                409,
                "Human approval is required before publishing this post."
            )

        updated = c.execute(
            """
            UPDATE posts
            SET status='publishing',error=NULL
            WHERE id=?
            AND status IN ('approved','scheduled')
            """,
            (post_id,)
        )

        if updated.rowcount != 1:
            raise HTTPException(
                409,
                "Post is already being processed."
            )

    try:
        # Immediate publishing does not wait for schedule time.
        # Only Instagram publishing is implemented.
        result = publish_post(dict(row))

        with connect() as c:
            c.execute(
                """
                UPDATE posts
                SET status='published',
                    instagram_id=?,
                    published_at=?,
                    error=NULL
                WHERE id=? AND status='publishing'
                """,
                (
                    result.get("instagram_id"),
                    now().isoformat(),
                    post_id
                )
            )

        log(
            "post_published_now",
            f"Instagram post #{post_id}"
        )

        return {
            "ok": True,
            "status": "published",
            "instagram_id": result.get("instagram_id"),
            "message": "Instagram post published successfully."
        }

    except Exception as exc:
        with connect() as c:
            c.execute(
                """
                UPDATE posts
                SET status='failed',error=?
                WHERE id=? AND status='publishing'
                """,
                (str(exc)[:1000], post_id)
            )

        log(
            "publish_error",
            f"Post #{post_id}: {exc}"
        )

        raise HTTPException(
            502,
            f"Instagram publishing failed: {exc}"
        )


# --------------------------------------------------
# RUN SERVER
# --------------------------------------------------

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app:app",
        host="127.0.0.1",
        port=int(os.getenv("PORT", "8502")),
        reload=False
    )
