
from __future__ import annotations

import os
import json
import time
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from dotenv import load_dotenv
from apscheduler.schedulers.background import BackgroundScheduler

load_dotenv()

# --------------------------------------------------
# WINDOWS-COMPATIBLE PATHS
# --------------------------------------------------

BASE = Path(__file__).resolve().parent
IS_VERCEL = os.getenv("VERCEL") == "1"
DATA = Path("/tmp/trendpilot-data") if IS_VERCEL else BASE / "data"
OUTPUTS = Path("/tmp/trendpilot-outputs") if IS_VERCEL else BASE / "outputs"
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
from imagegen import create_post_image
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

DAILY_TARGET = max(10, int(os.getenv("DAILY_POST_TARGET", "10")))
MAX_GENERATION_ATTEMPTS = max(
    DAILY_TARGET * 5,
    int(os.getenv("MAX_GENERATION_ATTEMPTS", str(DAILY_TARGET * 5)))
)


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


def connect():
    if USE_POSTGRES:
        import psycopg
        from psycopg.rows import dict_row
        url = DATABASE_URL.replace("postgres://", "postgresql://", 1)
        raw = psycopg.connect(url, connect_timeout=15, row_factory=dict_row)
        return PostgresConnection(raw)

    c = sqlite3.connect(str(DB), timeout=60, isolation_level="DEFERRED")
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
                    topic,source,url,score,discovered_at
                )
                VALUES(?,?,?,?,?)
                ON CONFLICT(topic) DO UPDATE SET
                    score=excluded.score,
                    source=excluded.source,
                    url=excluded.url
                """,
                (
                    topic,
                    t.get("source", ""),
                    t.get("url", ""),
                    int(t.get("score", 50)),
                    now().isoformat()
                )
            )

    log("trend_discovery", f"{len(found)} topics refreshed")
    return found


# --------------------------------------------------
# AUTOMATIC SCHEDULING
# --------------------------------------------------

def next_schedule_slots(count):
    slots = []
    current = now()
    candidate = []

    # 15 possible slots per day.
    for day_offset in range(0, 8):
        day = current.date() + timedelta(days=day_offset)

        for hour in range(8, 23):
            dt = datetime(
                day.year,
                day.month,
                day.day,
                hour,
                0,
                tzinfo=TZ
            )

            if dt > current + timedelta(minutes=5):
                candidate.append(dt)

    with connect() as c:
        used = {
            r["scheduled_at"]
            for r in c.execute("""
                SELECT scheduled_at
                FROM posts
                WHERE status IN (
                    'scheduled',
                    'pending_approval',
                    'approved',
                    'publishing',
                    'published'
                )
            """)
        }

    for dt in candidate:
        if dt.isoformat() not in used:
            slots.append(dt)

        if len(slots) >= count:
            break

    return slots


# --------------------------------------------------
# DAILY SUCCESSFUL POST GENERATION
# --------------------------------------------------

def autopilot():
    if not acquire_process_lock():
        log("autopilot", "Another process is already running.")
        return

    created = 0
    failed = 0
    attempts = 0

    try:
        try:
            discover_and_store()
        except Exception as exc:
            log("trend_discovery_error", str(exc))

        today = now().date().isoformat()

        # Count actual successful generations by creation date.
        # Rejected or published posts still count as generated.
        with connect() as c:
            existing = c.execute(
                """
                SELECT COUNT(*) AS n
                FROM posts
                WHERE substr(created_at,1,10)=?
                """,
                (today,)
            ).fetchone()["n"]

            trends = c.execute("""
                SELECT *
                FROM trends
                ORDER BY score DESC, discovered_at DESC
                LIMIT 100
            """).fetchall()

        needed = max(0, DAILY_TARGET - existing)

        if needed == 0:
            log("autopilot", "Daily generation target already met.")
            return

        if not trends:
            raise RuntimeError("No trends available for generation.")

        slots = next_schedule_slots(
            MAX_GENERATION_ATTEMPTS + needed
        )

        if not slots:
            raise RuntimeError("No available future schedule slots.")

        log(
            "autopilot_started",
            f"Target={DAILY_TARGET}, existing={existing}, needed={needed}"
        )

        trend_index = 0

        while (
            created < needed
            and attempts < MAX_GENERATION_ATTEMPTS
        ):
            attempts += 1

            try:
                trend = trends[trend_index % len(trends)]
                trend_index += 1

                topic = trend["topic"]

                # Generate AI caption, hashtags and image prompt.
                post = generate_post(
                    topic,
                    trend["source"] or ""
                )

                if not isinstance(post, dict):
                    raise RuntimeError("Invalid AI post response.")

                caption = str(post.get("caption", "")).strip()
                hashtags = post.get("hashtags", [])
                image_prompt = str(
                    post.get("image_prompt", "")
                ).strip()

                if not caption or not image_prompt:
                    raise RuntimeError("Incomplete generated content.")

                if not isinstance(hashtags, list) or not hashtags:
                    raise RuntimeError("Missing generated hashtags.")

                # Unsplash direct URL first, image API fallback.
                image_result = create_post_image(
                    image_prompt,
                    topic
                )

                if not image_result:
                    raise RuntimeError("Image generation returned no image.")

                image_result = str(image_result)

                if image_result.startswith("http://"):
                    raise RuntimeError("Image URL must use HTTPS.")

                if created >= len(slots):
                    raise RuntimeError("No available scheduling slots.")

                scheduled_at = slots[created]

                with connect() as c:
                    c.execute(
                        """
                        INSERT INTO posts(
                            trend_id,
                            topic,
                            caption,
                            hashtags,
                            image_path,
                            scheduled_at,
                            status,
                            created_at
                        )
                        VALUES(?,?,?,?,?,?,?,?)
                        """,
                        (
                            trend["id"],
                            topic,
                            caption,
                            json.dumps(hashtags),
                            image_result,
                            scheduled_at.isoformat(),
                            "pending_approval",
                            now().isoformat()
                        )
                    )

                created += 1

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

                # Continue until target or retry limit.

        log(
            "autopilot_completed",
            (
                f"Created={created}, failed={failed}, "
                f"attempts={attempts}, target={needed}"
            )
        )

        if created < needed:
            log(
                "daily_target_incomplete",
                f"Generated {created}/{needed}. Run autopilot again to retry."
            )

    except Exception as exc:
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
            WHERE status='approved'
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
                    WHERE id=? AND status='approved'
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

def post_json(row):
    d = dict(row)

    try:
        d["hashtags"] = json.loads(
            d.get("hashtags") or "[]"
        )
    except (ValueError, TypeError):
        d["hashtags"] = []

    image_path = d.get("image_path")

    if image_path and str(image_path).startswith(
        ("https://", "http://")
    ):
        d["image_url"] = image_path

    elif image_path:
        d["image_url"] = (
            f"/media/{Path(image_path).name}"
        )

    else:
        d["image_url"] = None

    return d


# --------------------------------------------------
# STARTUP AND SHUTDOWN
# --------------------------------------------------

@app.on_event("startup")
def startup():
    init_db()

    if not scheduler.running:
        scheduler.add_job(
            autopilot,
            "cron",
            hour=6,
            minute=5,
            id="daily_autopilot",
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

    with connect() as c:
        count = c.execute(
            """
            SELECT COUNT(*) AS n
            FROM posts
            WHERE substr(created_at,1,10)=?
            """,
            (now().date().isoformat(),)
        ).fetchone()["n"]

    if count < DAILY_TARGET:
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
            WHERE status!='failed'
            ORDER BY scheduled_at DESC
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

        counts = {
            r["status"]: r["n"]
            for r in c.execute(
                """
                SELECT status,COUNT(*) n
                FROM posts
                WHERE status!='failed'
                GROUP BY status
                """
            )
        }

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
            """,
            (now().date().isoformat(),)
        ).fetchone()["n"]

    return {
        "posts": [post_json(r) for r in posts],
        "trends": [dict(r) for r in trends],
        "counts": counts,
        "activity": [dict(r) for r in activity],
        "health": publishing_status(),
        "timezone": str(TZ),
        "daily_generated": daily_count,
        "daily_target": DAILY_TARGET
    }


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
        if not trends:
            raise RuntimeError("No trends available.")
        slots = next_schedule_slots(1)
        if not slots:
            raise RuntimeError("No available scheduling slot.")
        last_error = None
        for attempt, trend in enumerate(
            trends[:MAX_GENERATION_ATTEMPTS], start=1
        ):
            try:
                topic = trend["topic"]
                post = generate_post(
                    topic,
                    trend["source"] or ""
                )
                if not isinstance(post, dict):
                    raise RuntimeError("Invalid AI post response.")
                caption = str(post.get("caption", "")).strip()
                hashtags = post.get("hashtags", [])
                image_prompt = str(
                    post.get("image_prompt", "")
                ).strip()
                if not caption or not image_prompt:
                    raise RuntimeError("Incomplete generated content.")
                if not isinstance(hashtags, list) or not hashtags:
                    raise RuntimeError("Missing generated hashtags.")
                image_result = create_post_image(
                    image_prompt,
                    topic
                )
                if not image_result:
                    raise RuntimeError("Image generation failed.")
                image_result = str(image_result)
                if image_result.startswith("http://"):
                    raise RuntimeError("Image URL must use HTTPS.")
                with connect() as c:
                    c.execute(
                        """
                        INSERT INTO posts(
                            trend_id, topic, caption, hashtags,
                            image_path, scheduled_at, status, created_at
                        )
                        VALUES(?,?,?,?,?,?,?,?)
                        """,
                        (
                            trend["id"],
                            topic,
                            caption,
                            json.dumps(hashtags),
                            image_result,
                            slots[0].isoformat(),
                            "pending_approval",
                            now().isoformat()
                        )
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


# --------------------------------------------------
# APPROVE POST
# --------------------------------------------------

@app.post("/api/posts/{post_id}/approve")
def approve_post(post_id: int):
    with connect() as c:
        result = c.execute(
            """
            UPDATE posts
            SET status='approved',error=NULL
            WHERE id=? AND status='pending_approval'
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

        row = c.execute(
            "SELECT scheduled_at FROM posts WHERE id=?",
            (post_id,)
        ).fetchone()

    log("post_approved", f"Post #{post_id}")

    return {
        "ok": True,
        "status": "approved",
        "scheduled_at": row["scheduled_at"],
        "message": (
            "Approved. Instagram publishing will happen "
            "at the scheduled time."
        )
    }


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
            WHERE id=? AND status='pending_approval'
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
# MANUAL RESCHEDULING DISABLED
# --------------------------------------------------

@app.post("/api/posts/{post_id}/reschedule")
def reschedule(post_id: int, payload: dict):
    raise HTTPException(
        405,
        "Manual scheduling is disabled by design."
    )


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

        if row["status"] not in (
            "pending_approval",
            "approved"
        ):
            raise HTTPException(
                409,
                f"Post cannot be published from status: {row['status']}"
            )

        updated = c.execute(
            """
            UPDATE posts
            SET status='publishing',error=NULL
            WHERE id=?
            AND status IN ('pending_approval','approved')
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
