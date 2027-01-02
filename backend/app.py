
from __future__ import annotations

import os
import json
import io
import csv
import zipfile
import hashlib
import logging
import math
import random
import re
import time
import wave
import errno
import sqlite3
import shutil
import threading
import uuid
import requests
import hmac
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Request, Response, UploadFile, File, Form
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from dotenv import load_dotenv
from apscheduler.schedulers.background import BackgroundScheduler
from PIL import Image, ImageOps, UnidentifiedImageError
if __package__:
    from .post_utils import (
        deduplicate_caption_hashtags,
        hashtags_in_caption,
        normalize_hashtags,
    )
    from .recommendation import analyze_performance, prompt_context, rank_trends, topic_key
    from . import authentication, media_storage
else:  # Support `uvicorn app:app` when launched from the backend directory.
    from post_utils import (
        deduplicate_caption_hashtags,
        hashtags_in_caption,
        normalize_hashtags,
    )
    from recommendation import analyze_performance, prompt_context, rank_trends, topic_key
    import authentication
    import media_storage

load_dotenv()

# --------------------------------------------------
# WINDOWS-COMPATIBLE PATHS
# --------------------------------------------------

BASE = Path(__file__).resolve().parent
PROJECT_ROOT = BASE.parent
IS_VERCEL = os.getenv("VERCEL") == "1"
PERSISTENT_DATA_DIR = os.getenv("TRENDPILOT_DATA_DIR", "").strip()
if PERSISTENT_DATA_DIR:
    DATA = Path(PERSISTENT_DATA_DIR).expanduser()
    OUTPUTS = DATA / "outputs"
elif IS_VERCEL:
    DATA = Path("/tmp/trendpilot-data")
    OUTPUTS = Path("/tmp/trendpilot-outputs")
else:
    DATA = PROJECT_ROOT / "data"
    OUTPUTS = PROJECT_ROOT / "outputs"
STATIC = PROJECT_ROOT / "frontend" / "static"
DATA.mkdir(parents=True, exist_ok=True)
OUTPUTS.mkdir(parents=True, exist_ok=True)

# imagegen.py reads OUTPUTS_DIR during import.
os.environ["OUTPUTS_DIR"] = str(OUTPUTS)

TZ = ZoneInfo(os.getenv("TIMEZONE", "Asia/Kolkata"))
DB = DATA / "trendpilot.db"
LOCK_FILE = DATA / "autopilot.lock"

if __package__:
    from .trends import (
        discover_trends,
        display_title,
        diversify_topics,
        filter_software_it_topics,
        is_software_it_topic,
        valid_article_url,
        _topics_are_similar,
    )
    from .content import generate_post
    from .imagegen import (
        create_ai_post_image,
        create_post_image,
        create_reel_image,
        persist_image,
        search_unsplash_photo,
        cloudflare_image_status,
    )
    from .publisher import publish_post, publishing_status
    from . import reels as reel_tools
else:  # Support `uvicorn app:app` when launched from the backend directory.
    from trends import (
        discover_trends,
        display_title,
        diversify_topics,
        filter_software_it_topics,
        is_software_it_topic,
        valid_article_url,
        _topics_are_similar,
    )
    from content import generate_post
    from imagegen import (
        create_ai_post_image,
        create_post_image,
        create_reel_image,
        persist_image,
        search_unsplash_photo,
        cloudflare_image_status,
    )
    from publisher import publish_post, publishing_status
    import reels as reel_tools


# --------------------------------------------------
# APP CONFIGURATION
# --------------------------------------------------

app = FastAPI(title="TrendPilot AI 2.0")
logger = logging.getLogger(__name__)
scheduler = BackgroundScheduler(timezone=TZ)

_thread_lock = threading.Lock()
_process_lock_fd = None
_manual_post_jobs = set()
_manual_post_jobs_lock = threading.Lock()
_manual_post_batches: dict[str, dict] = {}
_manual_reel_batches: dict[str, dict] = {}
_manual_reel_batch_lock = threading.Lock()
_manual_reel_batch_active: set[str] = set()

AUTO_PUBLISH = os.getenv(
    "AUTO_PUBLISH", "false"
).lower() in ("1", "true", "yes", "on")
SCHEDULER_ENABLED = os.getenv(
    "SCHEDULER_ENABLED", "true"
).lower() in ("1", "true", "yes", "on")
MIN_SCHEDULE_GAP_MINUTES = max(
    30, int(os.getenv("MIN_SCHEDULE_GAP_MINUTES", "60"))
)
MEDIA_MIGRATION_TOKEN = os.getenv("MEDIA_MIGRATION_TOKEN", "")

DAILY_IMAGE_LIMIT = 15
REEL_IMAGE_COUNT = 4
REEL_DAILY_TARGET = max(0, min(3, int(os.getenv("REEL_DAILY_TARGET", "3"))))
TREND_DISCOVERY_INTERVAL_MINUTES = max(1, int(os.getenv("TREND_DISCOVERY_INTERVAL_MINUTES", "10")))
SUGGESTED_POST_TARGET = max(
    0, min(DAILY_IMAGE_LIMIT - 1,
           int(os.getenv("SUGGESTED_POST_TARGET", "5")))
)
DAILY_TARGET = max(
    1,
    min(
        DAILY_IMAGE_LIMIT - SUGGESTED_POST_TARGET,
        int(os.getenv("DAILY_POST_TARGET", str(DAILY_IMAGE_LIMIT - SUGGESTED_POST_TARGET))),
    ),
)
SUGGESTION_RUN_STALE_AFTER = timedelta(minutes=30)
STALE_SUGGESTION_ERROR = (
    "Generation stopped before completion; existing suggestions were preserved."
)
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

def normalize_database_url(value):
    """Accept standard PostgreSQL URLs and require TLS for Neon connections."""
    value = str(value or "").strip()
    if not value:
        if os.getenv("RENDER", "").lower() == "true":
            raise RuntimeError(
                "DATABASE_URL must be configured on Render; refusing to start with ephemeral SQLite."
            )
        return ""

    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname or ""
    except ValueError as exc:
        raise RuntimeError("DATABASE_URL is not a valid PostgreSQL URL.") from exc
    if parsed.scheme not in ("postgres", "postgresql") or not hostname:
        raise RuntimeError(
            "DATABASE_URL must use a PostgreSQL URL (postgres:// or postgresql://)."
        )

    # Neon connection strings normally include sslmode=require. Enforce TLS if
    # the URL was copied without its query parameters, while preserving any
    # stronger sslmode explicitly configured by the operator.
    if hostname.lower().endswith(".neon.tech"):
        query = parse_qsl(parsed.query, keep_blank_values=True)
        if not any(key.casefold() == "sslmode" for key, _ in query):
            query.append(("sslmode", "require"))
            value = urlunsplit(parsed._replace(query=urlencode(query)))
    return value


DATABASE_URL = normalize_database_url(os.getenv("DATABASE_URL", ""))
USE_POSTGRES = bool(DATABASE_URL)


class PostgresConnection:
    """Small DB-API compatibility layer for the app's SQLite-style queries."""
    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql, params=()):
        sql = sql.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
        # Psycopg treats every percent sign as a placeholder marker, including
        # literal LIKE patterns. Escape existing percent signs before replacing
        # the app's SQLite-style question mark parameters.
        sql = sql.replace("%", "%%")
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


media_storage.configure(connect, USE_POSTGRES)


def init_db():
    with connect() as c:
        if not USE_POSTGRES:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")

        blob_type = "BYTEA" if USE_POSTGRES else "BLOB"
        c.execute(f"""CREATE TABLE IF NOT EXISTS media_blobs(
            key TEXT PRIMARY KEY,
            content {blob_type} NOT NULL,
            updated_at TEXT NOT NULL
        )""")

        c.execute("""
            CREATE TABLE IF NOT EXISTS trends(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                topic TEXT UNIQUE,
                source TEXT,
                summary TEXT,
                url TEXT,
                score INTEGER DEFAULT 50,
                discovered_at TEXT
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS trend_post_generation(
                owner_user_id TEXT NOT NULL,
                trend_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                post_id INTEGER,
                error TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(owner_user_id,trend_id)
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
        c.execute("""
            CREATE TABLE IF NOT EXISTS daily_image_generation_usage(
                owner_user_id TEXT NOT NULL,
                run_date TEXT NOT NULL,
                generated_count INTEGER NOT NULL DEFAULT 0,
                reserved_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(owner_user_id,run_date)
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS reel_image_generation_usage(
                owner_user_id TEXT NOT NULL,
                run_date TEXT NOT NULL,
                generated_count INTEGER NOT NULL DEFAULT 0,
                reserved_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(owner_user_id,run_date)
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS users(
                id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS instagram_accounts(
                user_id TEXT PRIMARY KEY,
                ig_user_id TEXT NOT NULL UNIQUE,
                username TEXT NOT NULL,
                profile_picture_url TEXT,
                followers_count INTEGER,
                media_count INTEGER,
                access_token_ciphertext TEXT NOT NULL,
                token_expires_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS meta_authorizations(
                meta_id TEXT PRIMARY KEY,
                meta_user_id TEXT,
                display_name TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS auth_sessions(
                session_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                csrf_token TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS oauth_states(
                state_hash TEXT PRIMARY KEY,
                browser_nonce_hash TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS suggested_posts(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_user_id TEXT NOT NULL,
                suggestion_key TEXT NOT NULL,
                trend_id INTEGER,
                topic TEXT NOT NULL,
                source_url TEXT,
                source_context TEXT NOT NULL DEFAULT '',
                caption TEXT NOT NULL,
                hashtags TEXT NOT NULL,
                image_path TEXT NOT NULL,
                content_category TEXT NOT NULL,
                visual_style TEXT NOT NULL,
                recommendation_reason TEXT NOT NULL,
                ai_reach_potential TEXT NOT NULL,
                performance_source TEXT NOT NULL,
                performance_basis TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'suggested',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS instagram_performance_cache(
                owner_user_id TEXT PRIMARY KEY,
                refreshed_at TEXT NOT NULL,
                posts_json TEXT NOT NULL
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS instagram_insights_cache(
                owner_user_id TEXT NOT NULL,
                days INTEGER NOT NULL,
                refreshed_at TEXT NOT NULL,
                response_json TEXT NOT NULL,
                PRIMARY KEY(owner_user_id,days)
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS instagram_media_snapshot_cache(
                owner_user_id TEXT PRIMARY KEY,
                refreshed_at TEXT NOT NULL,
                posts_json TEXT NOT NULL
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS suggestion_generation_runs(
                owner_user_id TEXT NOT NULL,
                run_date TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT,
                generated_count INTEGER NOT NULL DEFAULT 0,
                error TEXT,
                PRIMARY KEY(owner_user_id,run_date)
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS reel_suggestions(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_user_id TEXT NOT NULL,
                topic_key TEXT NOT NULL,
                trend_id INTEGER,
                topic TEXT NOT NULL,
                source_url TEXT,
                video_prompt TEXT NOT NULL DEFAULT '',
                narration TEXT NOT NULL DEFAULT '',
                video_path TEXT,
                voiceover_path TEXT,
                subtitles_path TEXT,
                final_video_path TEXT,
                caption TEXT NOT NULL DEFAULT '',
                hashtags TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'trend_discovered',
                scheduled_at TEXT,
                linked_post_id INTEGER,
                instagram_id TEXT,
                error TEXT,
                provider TEXT NOT NULL DEFAULT 'local_motion_graphics',
                scenes_json TEXT NOT NULL DEFAULT '[]',
                thumbnail_path TEXT,
                generation_attempts INTEGER NOT NULL DEFAULT 0,
                next_retry_at TEXT,
                reservation_owner TEXT,
                reservation_date TEXT,
                reserved_images INTEGER NOT NULL DEFAULT 0,
                generated_images INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(owner_user_id,topic_key)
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
        ensure_column("trends", "summary", "TEXT")
        ensure_column("trends", "hashtags", "TEXT")
        ensure_column("trends", "processed", "INTEGER DEFAULT 0")
        ensure_column("trend_history", "hashtags", "TEXT")
        ensure_column("posts", "recommended_at", "TEXT")
        ensure_column("posts", "generation_attempt", "INTEGER DEFAULT 0")
        ensure_column("posts", "source_url", "TEXT")
        ensure_column("posts", "owner_user_id", "TEXT")
        ensure_column("posts", "suggestion_id", "INTEGER")
        ensure_column("posts", "publish_attempts", "INTEGER NOT NULL DEFAULT 0")
        ensure_column("posts", "publish_next_attempt_at", "TEXT")
        ensure_column("posts", "publishing_started_at", "TEXT")
        ensure_column("posts", "explicitly_scheduled", "INTEGER NOT NULL DEFAULT 0")
        ensure_column("posts", "approved_at", "TEXT")
        ensure_column("posts", "rejected_at", "TEXT")
        ensure_column(
            "suggested_posts",
            "visual_style",
            "TEXT NOT NULL DEFAULT 'Editorial photography'",
        )
        ensure_column("suggested_posts", "image_source_id", "TEXT")
        ensure_column("suggested_posts", "photographer_name", "TEXT")
        ensure_column("suggested_posts", "photographer_url", "TEXT")
        ensure_column("suggested_posts", "image_source_url", "TEXT")
        ensure_column("activity", "owner_user_id", "TEXT")
        # Meta-account based Instagram visibility: every Instagram account is
        # linked to the Meta authorization that granted its token, sessions
        # remember the active Instagram account, and posts carry the Instagram
        # account they were assigned to publish to.
        ensure_column("instagram_accounts", "meta_authorization_id", "TEXT")
        ensure_column("auth_sessions", "active_account_id", "TEXT")
        ensure_column("posts", "target_account_id", "TEXT")
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_accounts_meta ON instagram_accounts(meta_authorization_id)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_posts_target_account ON posts(target_account_id)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_posts_owner_schedule ON posts(owner_user_id,status,scheduled_at)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_posts_owner_created ON posts(owner_user_id,created_at DESC)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_trends_discovered ON trends(discovered_at,processed)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_activity_owner_created ON activity(owner_user_id,created_at)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_auth_sessions_expiry ON auth_sessions(expires_at)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_oauth_states_expiry ON oauth_states(expires_at)"
        )
        c.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_posts_suggestion_id ON posts(suggestion_id)"
        )
        c.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_suggestions_owner_key "
            "ON suggested_posts(owner_user_id,suggestion_key)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_suggestions_owner_status "
            "ON suggested_posts(owner_user_id,status,created_at)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_suggestions_owner_created "
            "ON suggested_posts(owner_user_id,created_at DESC,id DESC)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_reels_owner_status "
            "ON reel_suggestions(owner_user_id,status,created_at)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_reels_owner_created "
            "ON reel_suggestions(owner_user_id,created_at DESC,id DESC)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_posts_owner_target_created "
            "ON posts(owner_user_id,target_account_id,created_at DESC)"
        )
        ensure_column("posts", "post_type", "TEXT NOT NULL DEFAULT 'post'")
        ensure_column("posts", "reel_id", "INTEGER")
        ensure_column("reel_suggestions", "provider", "TEXT NOT NULL DEFAULT 'local_motion_graphics'")
        ensure_column("reel_suggestions", "source_context", "TEXT NOT NULL DEFAULT ''")
        ensure_column("reel_suggestions", "scenes_json", "TEXT NOT NULL DEFAULT '[]'")
        ensure_column("reel_suggestions", "thumbnail_path", "TEXT")
        ensure_column("reel_suggestions", "generation_attempts", "INTEGER NOT NULL DEFAULT 0")
        ensure_column("reel_suggestions", "next_retry_at", "TEXT")
        ensure_column("reel_suggestions", "reservation_owner", "TEXT")
        ensure_column("reel_suggestions", "reservation_date", "TEXT")
        ensure_column("reel_suggestions", "reserved_images", "INTEGER NOT NULL DEFAULT 0")
        ensure_column("reel_suggestions", "generated_images", "INTEGER NOT NULL DEFAULT 0")

        # Persistent per-post publishing audit log (survives dyno restarts).
        c.execute("""
            CREATE TABLE IF NOT EXISTS publish_logs(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                post_id INTEGER NOT NULL,
                owner_user_id TEXT NOT NULL,
                event TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT '',
                attempt INTEGER NOT NULL DEFAULT 0,
                ig_user_id TEXT,
                instagram_id TEXT,
                created_at TEXT NOT NULL
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_publish_logs_post "
            "ON publish_logs(post_id, owner_user_id, created_at)"
        )

        # Backfill: posts approved via the approve button before this fix were
        # stored with explicitly_scheduled=0, which blocked the scheduler.
        # Set it to 1 for all previously approved/scheduled/published posts.
        c.execute(
            """
            UPDATE posts
            SET explicitly_scheduled=1
            WHERE explicitly_scheduled=0
              AND status IN ('approved','scheduled','publishing','published')
              AND approved_at IS NOT NULL
              AND rejected_at IS NULL
            """
        )

        # Preserve the approval invariant for legacy queued posts during migration.
        c.execute("UPDATE posts SET approved_at=COALESCE(approved_at,created_at) WHERE status IN ('approved','scheduled','publishing','published') AND rejected_at IS NULL")
        c.execute("UPDATE posts SET rejected_at=COALESCE(rejected_at,created_at) WHERE status='rejected'")
        c.execute(
            "UPDATE reel_suggestions SET provider='local_motion_graphics' WHERE provider LIKE ?",
            ("%Google Flow%",),
        )
        stale_before = (now() - SUGGESTION_RUN_STALE_AFTER).isoformat()
        c.execute(
            """
            UPDATE suggestion_generation_runs
            SET status=CASE WHEN generated_count>0 THEN 'incomplete' ELSE 'failed' END,
                updated_at=?,completed_at=?,
                error=?
            WHERE status='running' AND updated_at<?
            """,
            (now().isoformat(), now().isoformat(), STALE_SUGGESTION_ERROR, stale_before),
        )
        c.execute(
            """UPDATE reel_suggestions SET status='failed',
               error=COALESCE(error,'Instagram publishing was interrupted; retry the approved Reel.'),
               updated_at=? WHERE status='publishing' AND linked_post_id IN
               (SELECT id FROM posts WHERE status='failed')""",
            (now().isoformat(),),
        )


def require_user(request: Request):
    # ----------------------------------------------------------------
    # LOCAL DEV AUTO-LOGIN
    # Activated only when ALL of these are true:
    #   1. LOCAL_DEV_AUTOLOGIN=true is set in the environment
    #   2. The app is using SQLite (USE_POSTGRES is False)
    #      — this means Render/Neon can never trigger this path,
    #        even if the env var were accidentally set there.
    # When active, the first Instagram account in the local SQLite DB
    # is used directly.  No session cookie, no OAuth, no Meta contact.
    # Live behaviour is completely unchanged.
    # ----------------------------------------------------------------
    if (
        not USE_POSTGRES
        and os.getenv("LOCAL_DEV_AUTOLOGIN", "").strip().lower() == "true"
    ):
        with connect() as c:
            account = c.execute(
                "SELECT * FROM instagram_accounts ORDER BY created_at LIMIT 1"
            ).fetchone()
        if account:
            account = dict(account)
            user_id = account["user_id"]
            # Stable CSRF token: HMAC of user_id with the encryption key.
            # Constant per-account so the JS can store and replay it.
            import hmac as _hmac, hashlib as _hashlib
            _key = os.getenv("TOKEN_ENCRYPTION_KEY", "local-dev-key").encode()
            csrf = _hmac.new(_key, user_id.encode(), _hashlib.sha256).hexdigest()
            return {
                "user_id": user_id,
                "csrf_token": csrf,
                "expires_at": "2099-01-01T00:00:00+00:00",
                "active_account_id": user_id,
                "ig_user_id": account.get("ig_user_id"),
                "username": account.get("username"),
                "profile_picture_url": account.get("profile_picture_url"),
                "followers_count": account.get("followers_count"),
                "media_count": account.get("media_count"),
            }
    raw_session = request.cookies.get(authentication.SESSION_COOKIE)
    with connect() as c:
        user = authentication.find_session(c, raw_session)
    if not user:
        raise HTTPException(401, "Please sign in with Instagram.")
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        csrf = request.headers.get("X-CSRF-Token", "")
        if not csrf or not hmac.compare_digest(csrf, user["csrf_token"]):
            raise HTTPException(403, "Invalid CSRF token.")
    return user


def owner_id(user):
    if not isinstance(user, dict) or not user.get("user_id"):
        raise HTTPException(401, "Please sign in with Instagram.")
    return str(user["user_id"])


def account_for_owner(user_id, *, with_token=False):
    with connect() as c:
        account = c.execute(
            "SELECT * FROM instagram_accounts WHERE user_id=?",
            (user_id,),
        ).fetchone()
    if not account:
        raise HTTPException(401, "Instagram account is no longer connected.")
    result = dict(account)
    if with_token:
        expires_at = result.get("token_expires_at")
        if expires_at and expires_at <= authentication.utc_iso():
            raise HTTPException(
                401,
                "Instagram authorization expired. Continue with Instagram to reconnect.",
            )
        try:
            result["access_token"] = authentication.decrypt_token(
                result.pop("access_token_ciphertext")
            )
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc
    else:
        result.pop("access_token_ciphertext", None)
    return result


def active_account_id(user):
    """Return the Instagram account the session is currently operating as."""
    if not isinstance(user, dict) or not user.get("user_id"):
        raise HTTPException(401, "Please sign in with Instagram.")
    return str(user.get("active_account_id") or user.get("user_id"))


def _account_is_expired(account):
    expires_at = (account or {}).get("token_expires_at")
    return bool(expires_at and expires_at <= authentication.utc_iso())


def _account_public(account):
    """Serialize an Instagram account without its stored token material."""
    result = dict(account or {})
    result.pop("access_token_ciphertext", None)
    result.pop("access_token", None)
    result["connected"] = not _account_is_expired(result)
    return result


def workspace_account_rows(workspace_id):
    """List every Instagram account granted by this Meta authorization.

    Legacy single-account rows that were stored before Meta authorizations
    existed keep working: their workspace id is their own user_id.
    """
    with connect() as c:
        rows = c.execute(
            """
            SELECT * FROM instagram_accounts
            WHERE meta_authorization_id=?
               OR (meta_authorization_id IS NULL AND user_id=?)
            ORDER BY created_at, username
            """,
            (workspace_id, workspace_id),
        ).fetchall()
    return [dict(row) for row in rows]


def workspace_account_ids(workspace_id):
    return [str(row["user_id"]) for row in workspace_account_rows(workspace_id)]


def account_for_workspace(workspace_id, *, with_token=False):
    """Load the first usable Instagram account granted by a Meta authorization."""
    candidates = [str(workspace_id)] + [
        account_id
        for account_id in workspace_account_ids(workspace_id)
        if account_id != str(workspace_id)
    ]
    last_error = None
    for account_id in candidates:
        try:
            return account_for_owner(account_id, with_token=with_token)
        except HTTPException as exc:
            last_error = exc
    if last_error is not None:
        raise last_error
    raise HTTPException(401, "Instagram account is no longer connected.")


def _account_belongs_to_workspace(account_row, workspace_id):
    meta_id = (account_row or {}).get("meta_authorization_id")
    if meta_id:
        return str(meta_id) == str(workspace_id)
    return str(account_row.get("user_id")) == str(workspace_id)


def _publish_account_for_row(row, user=None):
    """Resolve the Instagram account a queued or approved post must publish to.

    Priority: the account explicitly assigned to the post, then the session's
    active account, then the legacy owner id, then the first connected account
    of the post's Meta authorization. Expired or disconnected accounts are
    skipped so one expired authorization never blocks another.

    Falls back to `account_for_owner(owner_id)` for mocked tests that patch
    account_for_owner directly without setting up instagram_accounts rows.
    """
    row_dict = dict(row) if not isinstance(row, dict) else row
    workspace_id = str(row_dict.get("owner_user_id") or "").strip()
    target = str(row_dict.get("target_account_id") or "").strip()

    # Build the ordered list of candidate account ids to try.
    candidate_ids = []
    if target:
        candidate_ids.append(target)
    if user is not None:
        try:
            active = active_account_id(user)
        except HTTPException:
            active = ""
        if active and active not in candidate_ids:
            candidate_ids.append(active)
    if workspace_id and workspace_id not in candidate_ids:
        candidate_ids.append(workspace_id)

    # First try every candidate without the extra DB lookup; this keeps
    # mocked tests that patch account_for_owner globally working without
    # requiring extra connect() calls.
    last_error = None
    for account_id in candidate_ids:
        try:
            return account_for_owner(account_id, with_token=True)
        except HTTPException as exc:
            last_error = exc

    # If none of the simple candidates worked (e.g. workspace_id is a Meta
    # authorization id with multiple IG accounts underneath), enumerate the
    # real Instagram account rows that belong to this workspace.
    if workspace_id:
        for account_id in workspace_account_ids(workspace_id):
            if account_id in candidate_ids:
                continue
            with connect() as c:
                account_row = c.execute(
                    "SELECT * FROM instagram_accounts WHERE user_id=?",
                    (account_id,),
                ).fetchone()
            if account_row and not _account_belongs_to_workspace(dict(account_row), workspace_id):
                continue
            try:
                return account_for_owner(account_id, with_token=True)
            except HTTPException as exc:
                last_error = exc

    if last_error is not None:
        raise last_error
    raise HTTPException(401, "Instagram authorization expired. Continue with Instagram to reconnect.")


def authenticated_account_user_ids():
    """Return Meta authorization workspaces the user has actually authorized.

    Background draft, suggestion, and Reel automation must follow the
    currently authenticated Meta authorizations (a live browser session plus a
    usable stored token) instead of generating content for every account row
    that has ever connected. Legacy accounts without a Meta authorization map
    to their own workspace id.
    """
    timestamp = authentication.utc_iso()
    with connect() as c:
        c.execute("DELETE FROM auth_sessions WHERE expires_at<=?", (timestamp,))
        rows = c.execute(
            """
            SELECT DISTINCT COALESCE(a.meta_authorization_id, a.user_id) AS workspace_id
            FROM instagram_accounts a
            WHERE (a.token_expires_at IS NULL OR a.token_expires_at>?)
              AND EXISTS(
                  SELECT 1 FROM auth_sessions s
                  WHERE s.user_id IN (a.meta_authorization_id, a.user_id)
                    AND s.expires_at>?
              )
            ORDER BY workspace_id
            """,
            (timestamp, timestamp),
        ).fetchall()
    return [row["workspace_id"] for row in rows]


def _migrate_ownership(c, source_id, dest_id):
    """Move all content rows from source_id to dest_id without violating unique constraints.

    This is called during the OAuth callback when legacy per-IG-account rows
    need to be re-parented to the new Meta authorization workspace id.

    Strategy per table:
    - Tables with no uniqueness risk on (owner_user_id, *): plain UPDATE.
    - Tables with composite unique keys: for every row in the source that would
      collide with an existing destination row, delete the destination duplicate
      first so the UPDATE can proceed safely.  When both rows carry meaningful
      data the destination (workspace) record is kept, since it was written
      later under the new multi-account model.
    - Cache tables (single-column owner PK): just delete any existing dest row,
      then UPDATE the source rows; these are rebuilt on the next insights fetch.

    The operation is idempotent: if source_id == dest_id or source has no rows
    nothing changes.  Any partial failure rolls back with the surrounding
    transaction.
    """
    if source_id == dest_id:
        return

    # ------------------------------------------------------------------
    # 1. Tables safe with a plain UPDATE (no unique constraint on owner cols)
    # ------------------------------------------------------------------
    for table in ("posts", "activity"):
        c.execute(
            f"UPDATE {table} SET owner_user_id=? WHERE owner_user_id=?",
            (dest_id, source_id),
        )

    # ------------------------------------------------------------------
    # 2. suggested_posts — UNIQUE(owner_user_id, suggestion_key)
    # ------------------------------------------------------------------
    # Delete destination rows whose suggestion_key already exists in source
    # (source wins: its data is what we're migrating).
    if USE_POSTGRES:
        c.execute(
            """
            DELETE FROM suggested_posts
            WHERE owner_user_id=?
              AND suggestion_key IN (
                  SELECT suggestion_key FROM suggested_posts WHERE owner_user_id=?
              )
            """,
            (dest_id, source_id),
        )
    else:
        c.execute(
            """
            DELETE FROM suggested_posts
            WHERE owner_user_id=?
              AND suggestion_key IN (
                  SELECT suggestion_key FROM suggested_posts WHERE owner_user_id=?
              )
            """,
            (dest_id, source_id),
        )
    # Also fix foreign-key references: posts.suggestion_id links to
    # suggested_posts.id, but only by id; owner reassignment keeps ids stable.
    c.execute(
        "UPDATE suggested_posts SET owner_user_id=? WHERE owner_user_id=?",
        (dest_id, source_id),
    )

    # ------------------------------------------------------------------
    # 3. reel_suggestions — UNIQUE(owner_user_id, topic_key)
    # ------------------------------------------------------------------
    c.execute(
        """
        DELETE FROM reel_suggestions
        WHERE owner_user_id=?
          AND topic_key IN (
              SELECT topic_key FROM reel_suggestions WHERE owner_user_id=?
          )
        """,
        (dest_id, source_id),
    )
    c.execute(
        "UPDATE reel_suggestions SET owner_user_id=? WHERE owner_user_id=?",
        (dest_id, source_id),
    )

    # ------------------------------------------------------------------
    # 4. trend_post_generation — PRIMARY KEY(owner_user_id, trend_id)
    # ------------------------------------------------------------------
    c.execute(
        """
        DELETE FROM trend_post_generation
        WHERE owner_user_id=?
          AND trend_id IN (
              SELECT trend_id FROM trend_post_generation WHERE owner_user_id=?
          )
        """,
        (dest_id, source_id),
    )
    c.execute(
        "UPDATE trend_post_generation SET owner_user_id=? WHERE owner_user_id=?",
        (dest_id, source_id),
    )

    # ------------------------------------------------------------------
    # 5. daily_image_generation_usage — PRIMARY KEY(owner_user_id, run_date)
    # ------------------------------------------------------------------
    c.execute(
        """
        DELETE FROM daily_image_generation_usage
        WHERE owner_user_id=?
          AND run_date IN (
              SELECT run_date FROM daily_image_generation_usage WHERE owner_user_id=?
          )
        """,
        (dest_id, source_id),
    )
    c.execute(
        "UPDATE daily_image_generation_usage SET owner_user_id=? WHERE owner_user_id=?",
        (dest_id, source_id),
    )

    # ------------------------------------------------------------------
    # 6. reel_image_generation_usage — PRIMARY KEY(owner_user_id, run_date)
    # ------------------------------------------------------------------
    c.execute(
        """
        DELETE FROM reel_image_generation_usage
        WHERE owner_user_id=?
          AND run_date IN (
              SELECT run_date FROM reel_image_generation_usage WHERE owner_user_id=?
          )
        """,
        (dest_id, source_id),
    )
    c.execute(
        "UPDATE reel_image_generation_usage SET owner_user_id=? WHERE owner_user_id=?",
        (dest_id, source_id),
    )

    # ------------------------------------------------------------------
    # 7. suggestion_generation_runs — PRIMARY KEY(owner_user_id, run_date)
    # ------------------------------------------------------------------
    c.execute(
        """
        DELETE FROM suggestion_generation_runs
        WHERE owner_user_id=?
          AND run_date IN (
              SELECT suggestion_generation_runs.run_date
              FROM suggestion_generation_runs
              WHERE owner_user_id=?
          )
        """,
        (dest_id, source_id),
    )
    c.execute(
        "UPDATE suggestion_generation_runs SET owner_user_id=? WHERE owner_user_id=?",
        (dest_id, source_id),
    )

    # ------------------------------------------------------------------
    # 8. Cache tables — delete dest entry then update source
    #    These are rebuilt on demand so deleting duplicates is safe.
    # ------------------------------------------------------------------
    for cache_table in (
        "instagram_performance_cache",
        "instagram_media_snapshot_cache",
    ):
        c.execute(
            f"DELETE FROM {cache_table} WHERE owner_user_id=? AND EXISTS "
            f"(SELECT 1 FROM {cache_table} WHERE owner_user_id=?)",
            (dest_id, source_id),
        )
        c.execute(
            f"UPDATE {cache_table} SET owner_user_id=? WHERE owner_user_id=?",
            (dest_id, source_id),
        )

    # instagram_insights_cache — PRIMARY KEY(owner_user_id, days)
    c.execute(
        """
        DELETE FROM instagram_insights_cache
        WHERE owner_user_id=?
          AND days IN (
              SELECT days FROM instagram_insights_cache WHERE owner_user_id=?
          )
        """,
        (dest_id, source_id),
    )
    c.execute(
        "UPDATE instagram_insights_cache SET owner_user_id=? WHERE owner_user_id=?",
        (dest_id, source_id),
    )


def _oauth_error_redirect(message):
    from urllib.parse import quote

    return RedirectResponse("/?auth_error=" + quote(str(message)[:240]), status_code=303)


def clear_oauth_nonce_cookie(response, request):
    options = authentication.oauth_nonce_cookie_options(request)
    response.delete_cookie(
        key=options["key"],
        path=options["path"],
        httponly=options["httponly"],
        secure=options["secure"],
        samesite=options["samesite"],
    )


def _graph_request(path, params, token):
    version = os.getenv("META_API_VERSION", "v26.0")
    try:
        response = requests.get(
            f"https://graph.facebook.com/{version}/{path.lstrip('/')}",
            params={**params, "access_token": token},
            timeout=30,
        )
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError("Could not retrieve Instagram account information from Meta.") from exc
    if not response.ok or payload.get("error"):
        message = (payload.get("error") or {}).get("message", "Meta rejected the request.")
        raise RuntimeError(f"Meta account lookup failed: {message}")
    return payload


def _instagram_profiles_for_token(token):
    """Enumerate every professional Instagram account this Meta token reaches.

    Returns (profiles, tokens): profiles is a list of Instagram account nodes
    (id, username, profile picture, follower and media counts) and tokens maps
    each Instagram id to the access token that can publish for it (a page
    access token when available, otherwise the exchanged Meta token).
    """
    fields = "id,username,name,profile_picture_url,followers_count,media_count"
    try:
        direct = _graph_request("me", {"fields": fields}, token)
    except RuntimeError:
        direct = {}
    profiles = []
    tokens = {}
    if direct.get("id") and direct.get("username"):
        profiles.append(direct)
        tokens[str(direct["id"])] = token

    pages = _graph_request(
        "me/accounts",
        {
            "fields": (
                "id,name,access_token,instagram_business_account"
                "{id,username,profile_picture_url,followers_count,media_count}"
            ),
            "limit": 100,
        },
        token,
    )
    page_data = pages.get("data", [])
    print("META PAGE COUNT:", len(page_data))
    for page in page_data:
        instagram = page.get("instagram_business_account") or {}
        print("META PAGE ID:", page.get("id"))
        print("META PAGE NAME:", page.get("name"))
        print("META INSTAGRAM ID:", instagram.get("id"))
        print("META INSTAGRAM USERNAME:", instagram.get("username"))
        if instagram.get("id") and instagram.get("username"):
            profiles.append(instagram)
            tokens[str(instagram["id"])] = str(page.get("access_token") or token)

    unique_profiles = []
    seen_ids = set()
    for profile in profiles:
        profile_id = str(profile.get("id") or "")
        if not profile_id or profile_id in seen_ids:
            continue
        seen_ids.add(profile_id)
        unique_profiles.append(profile)
    return unique_profiles, tokens


def _instagram_profile_for_token(token):
    """Return the Instagram account the user signed in with."""
    profiles, _tokens = _instagram_profiles_for_token(token)
    if not profiles:
        raise RuntimeError(
            "Meta must return exactly one connected professional Instagram account. "
            "Check the account and Login for Business permissions."
        )
    return profiles[0]


def _meta_authorization_for_token(token):
    """Identify the Meta authorization (Facebook user) behind a token."""
    try:
        me = _graph_request("me", {"fields": "id,name"}, token)
    except RuntimeError:
        return None
    if not isinstance(me, dict) or not me.get("id"):
        return None
    return {
        "id": f"meta:{me['id']}",
        "display_name": str(me.get("name") or "Meta account"),
    }


def _token_expiration(payload):
    if "expires_in" not in payload:
        return None
    try:
        lifetime = int(payload["expires_in"])
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Meta returned an invalid access-token lifetime.") from exc
    if lifetime <= 0:
        raise RuntimeError("Meta returned an expired Instagram access token.")
    return authentication.utc_iso(authentication.utc_now() + timedelta(seconds=lifetime))


def _safe_oauth_error_value(value, secrets_to_redact):
    text = str(value or "")
    for secret in secrets_to_redact:
        if secret:
            text = text.replace(secret, "[redacted]")
    return "".join(
        character if character >= " " and character != "\x7f" else " "
        for character in text
    )[:500]


def _safe_oauth_host(host):
    cleaned = "".join(
        character
        for character in (host or "").lower()
        if character.isalnum() or character in ".-:"
    )
    return cleaned[:253] or "-"


def _oauth_request_diagnostics(request):
    forwarded_proto = request.headers.get("x-forwarded-proto", "")
    forwarded_proto = forwarded_proto.split(",", 1)[0].strip().lower()
    if forwarded_proto not in ("http", "https"):
        forwarded_proto = "absent" if not forwarded_proto else "other"
    return {
        "request_scheme": request.url.scheme,
        "forwarded_proto": forwarded_proto,
        "request_host": _safe_oauth_host(request.url.hostname),
    }


@app.get("/auth/instagram")
def instagram_oauth_start(request: Request):
    try:
        authentication.validate_encryption_key()
        authentication.oauth_redirect_uri()
        with connect() as c:
            state, browser_nonce = authentication.new_oauth_state(c)
        url = authentication.instagram_oauth_url(state)
        nonce_cookie_options = authentication.oauth_nonce_cookie_options(request)
    except RuntimeError as exc:
        return _oauth_error_redirect(str(exc))

    request_diagnostics = _oauth_request_diagnostics(request)
    callback_host = _safe_oauth_host(
        urlsplit(authentication.oauth_redirect_uri()).hostname
    )
    host_matches_callback = request_diagnostics["request_host"] == callback_host
    log_start = logger.info if host_matches_callback else logger.warning
    log_start(
        "Instagram OAuth start: request_scheme=%s forwarded_proto=%s "
        "request_host=%s callback_host=%s host_matches_callback=%s "
        "nonce_cookie_secure=%s nonce_cookie_samesite=%s nonce_cookie_path=%s "
        "nonce_cookie_domain=host-only",
        request_diagnostics["request_scheme"],
        request_diagnostics["forwarded_proto"],
        request_diagnostics["request_host"],
        callback_host,
        host_matches_callback,
        nonce_cookie_options["secure"],
        nonce_cookie_options["samesite"],
        nonce_cookie_options["path"],
    )
    response = RedirectResponse(url, status_code=302)
    response.set_cookie(
        value=browser_nonce,
        **nonce_cookie_options,
    )
    return response


@app.get("/api/auth/instagram-start")
def instagram_oauth_start_url():
    """Return the OAuth entry URL on the same host as the configured callback."""
    try:
        callback = urlsplit(authentication.oauth_redirect_uri())
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    # The callback URL has already been restricted to HTTPS and the expected
    # path. Keep its host as the browser-visible OAuth host so its host-only
    # nonce cookie will be sent back on the callback.
    return {"url": f"{callback.scheme}://{callback.netloc}/auth/instagram"}


@app.get("/auth/instagram/callback")
def instagram_oauth_callback(request: Request):
    state = request.query_params.get("state", "")
    browser_nonce = request.cookies.get(authentication.OAUTH_NONCE_COOKIE, "")
    with connect() as c:
        state_valid, state_reason = authentication.consume_oauth_state_with_reason(
            c, state, browser_nonce
        )
    if not state_valid:
        request_diagnostics = _oauth_request_diagnostics(request)
        logger.warning(
            "Instagram OAuth state verification failed: reason=%s "
            "state_present=%s nonce_cookie_present=%s request_scheme=%s "
            "forwarded_proto=%s request_host=%s",
            state_reason,
            bool(state),
            bool(browser_nonce),
            request_diagnostics["request_scheme"],
            request_diagnostics["forwarded_proto"],
            request_diagnostics["request_host"],
        )
        response = _oauth_error_redirect("Instagram sign-in could not be verified. Please retry.")
        clear_oauth_nonce_cookie(response, request)
        return response

    provider_error = request.query_params.get("error_description") or request.query_params.get("error")
    if provider_error:
        response = _oauth_error_redirect("Instagram authorization was cancelled or denied.")
        clear_oauth_nonce_cookie(response, request)
        return response

    code = request.query_params.get("code", "")
    if not code:
        response = _oauth_error_redirect("Meta did not return an authorization code.")
        clear_oauth_nonce_cookie(response, request)
        return response

    try:
        app_id = os.getenv("META_APP_ID", "").strip()
        app_secret = os.getenv("META_APP_SECRET", "").strip()
        if not app_id or not app_secret:
            raise RuntimeError("META_APP_ID and META_APP_SECRET are required for Instagram OAuth.")
        version = os.getenv("META_API_VERSION", "v26.0")
        exchange = requests.get(
            f"https://graph.facebook.com/{version}/oauth/access_token",
            params={
                "client_id": app_id,
                "client_secret": app_secret,
                "redirect_uri": authentication.oauth_redirect_uri(),
                "code": code,
            },
            timeout=30,
        )
        token_payload = exchange.json()
        if not isinstance(token_payload, dict):
            token_payload = {}
        meta_error = token_payload.get("error")
        if not exchange.ok or meta_error or not token_payload.get("access_token"):
            error = meta_error if isinstance(meta_error, dict) else {}
            secrets_to_redact = (
                app_secret,
                code,
                token_payload.get("access_token"),
            )
            status = exchange.status_code
            message = _safe_oauth_error_value(
                error.get("message") or meta_error or "Meta returned no access token.",
                secrets_to_redact,
            )
            error_type = _safe_oauth_error_value(error.get("type"), secrets_to_redact)
            error_code = _safe_oauth_error_value(error.get("code"), secrets_to_redact)
            error_subcode = _safe_oauth_error_value(
                error.get("error_subcode"), secrets_to_redact
            )
            logger.error(
                "Meta OAuth token exchange failed: endpoint=graph.facebook.com/%s/"
                "oauth/access_token status=%s error_type=%s error_code=%s "
                "error_subcode=%s message=%s",
                version,
                status,
                error_type or "-",
                error_code or "-",
                error_subcode or "-",
                message,
            )
            details = f" (type={error_type}, code={error_code}, subcode={error_subcode})"
            raise RuntimeError(
                f"Meta token exchange failed (HTTP {status}): {message}{details}"
            )
        token = token_payload["access_token"]
        profile = _instagram_profile_for_token(token)
        profiles, profile_tokens = _instagram_profiles_for_token(token)
        if str(profile.get("id")) not in {
            str(item.get("id")) for item in profiles
        }:
            profiles.insert(0, profile)
        profile_tokens.setdefault(str(profile.get("id")), token)
        if not profiles:
            profiles = [profile]
        meta_authorization = _meta_authorization_for_token(token) or {
            "id": f"ig:{profile['id']}",
            "display_name": str(profile.get("username") or "Instagram account"),
        }
        workspace_id = str(meta_authorization["id"])
        token_expires_at = _token_expiration(token_payload)
        timestamp = authentication.utc_iso()
        active_user_id = None
        account_user_ids = []
        with connect() as c:
            c.execute(
                """
                INSERT INTO meta_authorizations(
                    meta_id,meta_user_id,display_name,created_at,updated_at
                ) VALUES(?,?,?,?,?)
                ON CONFLICT(meta_id) DO UPDATE SET
                    display_name=excluded.display_name,
                    updated_at=excluded.updated_at
                """,
                (workspace_id, None, str(meta_authorization["display_name"]), timestamp, timestamp),
            )
            # Upsert every Instagram account this Meta authorization reaches.
            # The UNIQUE(ig_user_id) constraint plus this lookup keep repeated
            # OAuth callbacks from ever duplicating connected accounts.
            for account_profile in profiles:
                account_id = str(account_profile["id"])
                encrypted_account_token = authentication.encrypt_token(
                    profile_tokens.get(account_id, token)
                )
                existing = c.execute(
                    "SELECT user_id FROM instagram_accounts WHERE ig_user_id=?",
                    (account_id,),
                ).fetchone()
                if existing:
                    account_user_id = existing["user_id"]
                    c.execute(
                        """
                        UPDATE instagram_accounts
                        SET username=?,profile_picture_url=?,followers_count=?,media_count=?,
                            access_token_ciphertext=?,token_expires_at=?,
                            meta_authorization_id=?,updated_at=?
                        WHERE user_id=?
                        """,
                        (
                            str(account_profile["username"]),
                            account_profile.get("profile_picture_url"),
                            account_profile.get("followers_count"),
                            account_profile.get("media_count"),
                            encrypted_account_token,
                            token_expires_at,
                            workspace_id,
                            timestamp,
                            account_user_id,
                        ),
                    )
                else:
                    account_user_id = uuid.uuid4().hex
                    c.execute(
                        "INSERT INTO users(id,created_at) VALUES(?,?)",
                        (account_user_id, timestamp),
                    )
                    c.execute(
                        """
                        INSERT INTO instagram_accounts(
                            user_id,ig_user_id,username,profile_picture_url,
                            followers_count,media_count,access_token_ciphertext,
                            token_expires_at,meta_authorization_id,
                            created_at,updated_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            account_user_id,
                            account_id,
                            str(account_profile["username"]),
                            account_profile.get("profile_picture_url"),
                            account_profile.get("followers_count"),
                            account_profile.get("media_count"),
                            encrypted_account_token,
                            token_expires_at,
                            workspace_id,
                            timestamp,
                            timestamp,
                        ),
                    )
                account_user_ids.append(account_user_id)
                if account_id == str(profile.get("id")):
                    active_user_id = account_user_id

            # Content is owned by the Meta authorization workspace, not by an
            # individual Instagram account, so generated posts, suggestions,
            # and Reels stay shared when the active account switches. Legacy
            # rows owned by a pre-Meta account id migrate to the workspace on
            # reconnect; rows owned by other authorizations never move.
            for legacy_account_id in set(account_user_ids):
                _migrate_ownership(c, legacy_account_id, workspace_id)
            # Legacy single-account rows were stored without an owner. The
            # authorization that just connected adopts those unclaimed rows so
            # its dashboard, calendar, and publishing history stay complete.
            c.execute(
                "UPDATE posts SET owner_user_id=? WHERE owner_user_id IS NULL",
                (workspace_id,),
            )
            c.execute(
                "UPDATE activity SET owner_user_id=? WHERE owner_user_id IS NULL",
                (workspace_id,),
            )
            authentication.revoke_session(
                c, request.cookies.get(authentication.SESSION_COOKIE)
            )
            raw_session, _, _ = authentication.create_session(
                c, workspace_id, active_account_id=active_user_id
            )
        response = RedirectResponse("/#dashboard", status_code=303)
        response.set_cookie(
            value=raw_session,
            **authentication.session_cookie_options(request),
        )
        clear_oauth_nonce_cookie(response, request)
        return response
    except (requests.RequestException, ValueError, RuntimeError) as exc:
        response = _oauth_error_redirect(str(exc))
        clear_oauth_nonce_cookie(response, request)
        return response


@app.get("/api/auth/me")
def auth_me(request: Request):
    try:
        user = require_user(request)
    except HTTPException as exc:
        if exc.status_code == 401:
            return {"authenticated": False}
        raise
    current_owner = owner_id(user)
    account = account_for_owner(active_account_id(user))
    if account.get("token_expires_at") and account["token_expires_at"] <= authentication.utc_iso():
        return {
            "authenticated": False,
            "reason": "Instagram authorization expired. Continue with Instagram to reconnect.",
        }
    workspace_accounts = [
        _account_public(row) for row in workspace_account_rows(current_owner)
    ]
    with connect() as c:
        meta_rows = c.execute(
            "SELECT meta_id,display_name FROM meta_authorizations ORDER BY created_at,meta_id"
        ).fetchall()
    meta_authorizations = []
    for meta_row in meta_rows:
        meta_accounts = [
            _account_public(row)
            for row in workspace_account_rows(meta_row["meta_id"])
        ]
        meta_authorizations.append({
            "id": meta_row["meta_id"],
            "display_name": meta_row["display_name"],
            "active": str(meta_row["meta_id"]) == str(current_owner),
            "accounts": meta_accounts,
            "connected": any(item["connected"] for item in meta_accounts),
        })
    active_meta = next(
        (item for item in meta_authorizations if item["active"]),
        None,
    )
    return {
        "authenticated": True,
        "account": {
            "user_id": account["user_id"],
            "username": account["username"],
            "profile_picture_url": account["profile_picture_url"],
            "followers_count": account["followers_count"],
            "media_count": account["media_count"],
        },
        "active_account_id": account["user_id"],
        "accounts": workspace_accounts,
        "meta": active_meta,
        "meta_authorizations": meta_authorizations,
        "csrf_token": user["csrf_token"],
    }


@app.post("/api/auth/logout")
def auth_logout(request: Request, response: Response, user=Depends(require_user)):
    with connect() as c:
        authentication.revoke_session(
            c, request.cookies.get(authentication.SESSION_COOKIE)
        )
    response.delete_cookie(
        key=authentication.SESSION_COOKIE,
        path="/",
        httponly=True,
        secure=authentication.secure_cookie_for(request),
        samesite="lax",
    )
    return {"ok": True}


def _require_workspace_account(account_id, workspace_id):
    """Load an Instagram account after proving it belongs to the workspace."""
    with connect() as c:
        row = c.execute(
            "SELECT * FROM instagram_accounts WHERE user_id=?",
            (str(account_id),),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Instagram account not found for this Meta authorization.")
    if not _account_belongs_to_workspace(dict(row), workspace_id):
        raise HTTPException(403, "This Instagram account belongs to a different Meta authorization.")
    return dict(row)


@app.get("/api/auth/accounts")
def auth_accounts(request: Request, user=Depends(require_user)):
    """List connected Meta authorizations and their Instagram accounts."""
    current_owner = owner_id(user)
    with connect() as c:
        meta_rows = c.execute(
            "SELECT meta_id,display_name FROM meta_authorizations ORDER BY created_at,meta_id"
        ).fetchall()
    meta_authorizations = []
    for meta_row in meta_rows:
        meta_accounts = [
            _account_public(row) for row in workspace_account_rows(meta_row["meta_id"])
        ]
        meta_authorizations.append({
            "id": meta_row["meta_id"],
            "display_name": meta_row["display_name"],
            "active": str(meta_row["meta_id"]) == str(current_owner),
            "accounts": meta_accounts,
            "connected": any(item["connected"] for item in meta_accounts),
        })
    return {
        "active_account": _account_public(account_for_owner(active_account_id(user))),
        "accounts": [_account_public(row) for row in workspace_account_rows(current_owner)],
        "meta_authorizations": meta_authorizations,
    }


@app.post("/api/auth/accounts/active")
def set_active_instagram_account(payload: dict, request: Request, user=Depends(require_user)):
    """Switch the session's active Instagram account within the active Meta authorization."""
    current_owner = owner_id(user)
    account_id = str(payload.get("account_id") or "").strip()
    if not account_id:
        raise HTTPException(422, "account_id is required.")
    account = _require_workspace_account(account_id, current_owner)
    with connect() as c:
        updated = authentication.update_session(
            c,
            request.cookies.get(authentication.SESSION_COOKIE),
            active_account_id=str(account["user_id"]),
        )
    if not updated:
        raise HTTPException(401, "Please sign in with Instagram.")
    log(
        "instagram_account_switched",
        f"Active Instagram account switched to {account['username']}.",
        current_owner,
    )
    return {"ok": True, "active_account": _account_public(account)}


@app.post("/api/auth/meta/active")
def set_active_meta_authorization(payload: dict, request: Request, user=Depends(require_user)):
    """Switch the session to a previously saved Meta authorization without reconnecting."""
    meta_id = str(payload.get("meta_id") or "").strip()
    if not meta_id:
        raise HTTPException(422, "meta_id is required.")
    with connect() as c:
        meta_row = c.execute(
            "SELECT meta_id FROM meta_authorizations WHERE meta_id=?",
            (meta_id,),
        ).fetchone()
    if not meta_row:
        raise HTTPException(404, "Meta authorization not found.")
    accounts = workspace_account_rows(meta_id)
    active_account_id = str(accounts[0]["user_id"]) if accounts else None
    with connect() as c:
        updated = authentication.update_session(
            c,
            request.cookies.get(authentication.SESSION_COOKIE),
            user_id=meta_id,
            active_account_id=active_account_id,
        )
    if not updated:
        raise HTTPException(401, "Please sign in with Instagram.")
    log("meta_authorization_switched", f"Active Meta authorization switched to {meta_id}.", meta_id)
    return {
        "ok": True,
        "meta_id": meta_id,
        "active_account_id": active_account_id,
        "accounts": [_account_public(row) for row in accounts],
    }


@app.delete("/api/auth/meta/{meta_id}")
def disconnect_meta_authorization(meta_id: str, request: Request, user=Depends(require_user)):
    """Disconnect one Meta authorization without touching any other authorization.

    Shared AI-generated content owned by the workspace is preserved so the
    records reappear if the same Meta account reconnects later.
    """
    meta_id = str(meta_id)
    with connect() as c:
        meta_row = c.execute(
            "SELECT meta_id FROM meta_authorizations WHERE meta_id=?",
            (meta_id,),
        ).fetchone()
        removed = c.execute(
            """
            SELECT user_id FROM instagram_accounts
            WHERE meta_authorization_id=?
               OR (meta_authorization_id IS NULL AND user_id=?)
            """,
            (meta_id, meta_id),
        ).fetchall()
        removed_ids = [str(row["user_id"]) for row in removed]
        placeholders = ",".join("?" for _ in removed_ids) or "NULL"
        # Drop explicit publishing targets that pointed at the disconnected
        # accounts; publishing falls back to the active connected account.
        c.execute(
            f"UPDATE posts SET target_account_id=NULL WHERE target_account_id IN ({placeholders})",
            tuple(removed_ids),
        )
        c.execute(
            f"DELETE FROM instagram_accounts WHERE user_id IN ({placeholders})",
            tuple(removed_ids),
        )
        c.execute(
            "DELETE FROM auth_sessions WHERE user_id=? OR active_account_id IN "
            f"({placeholders})",
            (meta_id, *removed_ids),
        )
        cache_ids = [meta_id] + removed_ids
        cache_placeholders = ",".join("?" for _ in cache_ids)
        for cache_table in (
            "instagram_insights_cache",
            "instagram_media_snapshot_cache",
            "instagram_performance_cache",
        ):
            c.execute(
                f"DELETE FROM {cache_table} WHERE owner_user_id IN ({cache_placeholders})",
                tuple(cache_ids),
            )
        c.execute("DELETE FROM meta_authorizations WHERE meta_id=?", (meta_id,))
    log("meta_authorization_disconnected", f"Disconnected Meta authorization {meta_id}.", meta_id)
    return {
        "ok": True,
        "meta_id": meta_id,
        "removed_accounts": removed_ids,
        "meta_row_existed": bool(meta_row),
    }


@app.delete("/api/auth/accounts/{account_id}")
def disconnect_instagram_account(account_id: str, request: Request, user=Depends(require_user)):
    """Disconnect a single Instagram account, keeping every other account connected."""
    current_owner = owner_id(user)
    account = _require_workspace_account(account_id, current_owner)
    with connect() as c:
        c.execute(
            "UPDATE posts SET target_account_id=NULL WHERE target_account_id=?",
            (str(account["user_id"]),),
        )
        c.execute(
            "DELETE FROM instagram_accounts WHERE user_id=?",
            (str(account["user_id"]),),
        )
        # Query remaining accounts within the same transaction so the DELETE
        # above is visible and the fallback reflects the post-disconnect state.
        remaining_rows = c.execute(
            """
            SELECT user_id FROM instagram_accounts
            WHERE meta_authorization_id=?
               OR (meta_authorization_id IS NULL AND user_id=?)
            ORDER BY created_at, username
            """,
            (current_owner, current_owner),
        ).fetchall()
        fallback = str(remaining_rows[0]["user_id"]) if remaining_rows else None
        if fallback:
            authentication.update_session(
                c,
                request.cookies.get(authentication.SESSION_COOKIE),
                active_account_id=fallback,
            )
        else:
            authentication.revoke_session(
                c, request.cookies.get(authentication.SESSION_COOKIE)
            )
        for cache_table in (
            "instagram_insights_cache",
            "instagram_media_snapshot_cache",
            "instagram_performance_cache",
        ):
            c.execute(
                f"DELETE FROM {cache_table} WHERE owner_user_id=?",
                (str(account["user_id"]),),
            )
    log(
        "instagram_account_disconnected",
        f"Disconnected Instagram account {account.get('username')}.",
        current_owner,
    )
    return {"ok": True, "active_account_id": fallback, "session_revoked": fallback is None}


@app.middleware("http")
async def redact_oauth_callback_query_from_access_logs(request: Request, call_next):
    response = await call_next(request)
    if request.url.path == "/auth/instagram/callback":
        request.scope["query_string"] = b""
    return response


def log(event, detail="", user_id=None):
    try:
        with connect() as c:
            c.execute(
                """
                INSERT INTO activity(event,detail,created_at,owner_user_id)
                VALUES(?,?,?,?)
                """,
                (event, str(detail)[:1000], now().isoformat(), user_id)
            )
    except Exception as exc:
        print(f"Activity logging failed: {exc}")


def _log_publishing_event(event, detail, user_id):
    try:
        log(event, detail, user_id)
    except Exception:
        logger.exception("Non-fatal publishing activity log failure.")


def _write_publish_log(post_id, owner_user_id, event, detail="", attempt=0,
                       ig_user_id=None, instagram_id=None):
    """Write a durable per-post publishing audit record to publish_logs."""
    try:
        with connect() as c:
            c.execute(
                """
                INSERT INTO publish_logs(post_id, owner_user_id, event, detail,
                                         attempt, ig_user_id, instagram_id, created_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(post_id),
                    str(owner_user_id),
                    str(event)[:100],
                    str(detail)[:2000],
                    int(attempt),
                    str(ig_user_id) if ig_user_id else None,
                    str(instagram_id) if instagram_id else None,
                    now().isoformat(),
                ),
            )
    except Exception:
        logger.exception("Non-fatal publish_logs write failure for post #%s.", post_id)


def acquire_process_lock():
    """
    Acquire a kernel-managed lock shared by threads and processes.
    A crashed process releases the lock automatically; the file itself is not
    deleted, so one process cannot remove another process's active lock.
    """
    global _process_lock_fd
    if not _thread_lock.acquire(blocking=False):
        return False

    fd = None
    try:
        fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_RDWR, 0o600)
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
            os.fsync(fd)
        os.lseek(fd, 0, os.SEEK_SET)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode("ascii"))
        os.fsync(fd)
        _process_lock_fd = fd
        return True
    except OSError as exc:
        if fd is not None:
            os.close(fd)
        _thread_lock.release()
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise
    except Exception:
        if fd is not None:
            os.close(fd)
        if _thread_lock.locked():
            _thread_lock.release()
        raise


def release_process_lock():
    global _process_lock_fd
    fd = _process_lock_fd
    _process_lock_fd = None
    try:
        if fd is not None:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
    finally:
        if _thread_lock.locked():
            _thread_lock.release()


# --------------------------------------------------
# TREND DISCOVERY
# --------------------------------------------------

def _discover_and_store():
    found = discover_trends()
    if not isinstance(found, list):
        raise RuntimeError("Trend discovery returned invalid data.")
    found = filter_software_it_topics(found)
    found = sorted(found, key=lambda item: str(item.get("topic", "")).strip().casefold())
    for attempt in range(4):
        try:
            with connect() as c:
                for t in found:
                    topic = str(t.get("topic", "")).strip()
                    if not topic:
                        continue
                    c.execute(
                        """
                        INSERT INTO trends(topic,source,summary,url,score,discovered_at,category,hashtags)
                        VALUES(?,?,?,?,?,?,?,?)
                        ON CONFLICT(topic) DO UPDATE SET
                            score=excluded.score,
                            source=excluded.source,
                            summary=excluded.summary,
                            url=excluded.url,
                            discovered_at=excluded.discovered_at,
                            category=COALESCE(excluded.category,trends.category),
                            hashtags=COALESCE(excluded.hashtags,trends.hashtags)
                        """,
                        (topic, t.get("source", ""), t.get("summary", ""), t.get("url", ""),
                         t.get("popularity", t.get("score")), now().isoformat(),
                         t.get("category", "Trending"), json.dumps(t.get("hashtags", [])))
                    )
                    c.execute(
                        """
                        INSERT INTO trend_history(topic,source,url,category,popularity,discovered_at,processed,hashtags)
                        VALUES(?,?,?,?,?,?,0,?)
                        """,
                        (topic, t.get("source", ""), t.get("url", ""),
                         t.get("category", "Trending"), t.get("popularity", t.get("score")),
                         now().isoformat(), json.dumps(t.get("hashtags", [])))
                    )
                c.execute(
                    """INSERT INTO automation_state(key,value,updated_at) VALUES(?,?,?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
                    ("trend_last_refresh", now().isoformat(), now().isoformat())
                )
                c.execute(
                    "INSERT INTO automation_state(key,value,updated_at) VALUES('trend_discovery_status','complete',?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                    (now().isoformat(),)
                )
                c.execute("DELETE FROM automation_state WHERE key='trend_discovery_error'")
            break
        except Exception as exc:
            sqlstate = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
            if sqlstate not in ("40P01", "40001") or attempt == 3:
                raise
            delay = 0.5 * (2 ** attempt)
            log("trend_discovery_retry", f"Database conflict ({sqlstate}); retry {attempt + 1}/3 in {delay}s")
            import time
            time.sleep(delay)
    _invalidate_dashboard_trends_cache()
    log("trend_discovery", f"{len(found)} topics refreshed")
    return found

def discover_and_store():
    """Run a refresh with durable dashboard status and useful failure details."""
    timestamp = now().isoformat()
    with connect() as c:
        c.execute(
            "INSERT INTO automation_state(key,value,updated_at) VALUES('trend_discovery_status','running',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
            (timestamp,),
        )
        c.execute("DELETE FROM automation_state WHERE key='trend_discovery_error'")
    try:
        return _discover_and_store()
    except Exception as exc:
        detail = str(exc)[:1000]
        with connect() as c:
            c.execute(
                "INSERT INTO automation_state(key,value,updated_at) VALUES('trend_discovery_status','failed',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                (now().isoformat(),),
            )
            c.execute(
                "INSERT INTO automation_state(key,value,updated_at) VALUES('trend_discovery_error',?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                (detail, now().isoformat()),
            )
        raise


def claim_daily_generation_run(run_date, user_id):
    run_key = f"{run_date}:{user_id}"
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
            (run_key, token, timestamp, timestamp),
        )
        if inserted.rowcount == 1:
            return token

        existing = c.execute(
            "SELECT status,run_token,updated_at,error FROM daily_generation_runs WHERE run_date=?",
            (run_key,),
        ).fetchone()
        if not existing or existing["status"] == "complete":
            return None
        if existing["status"] == "failed" and str(existing["error"] or "").startswith("permanent:"):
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
                token, timestamp, timestamp, run_key,
                existing["run_token"], existing["updated_at"],
            ),
        )
        return token if claimed.rowcount == 1 else None


def claim_trend_generation(user_id, trend_id):
    """Claim a trend once across scheduled and manually requested generation."""
    timestamp = now().isoformat()
    with connect() as c:
        existing = c.execute(
            "SELECT status,updated_at FROM trend_post_generation WHERE owner_user_id=? AND trend_id=?",
            (str(user_id), int(trend_id)),
        ).fetchone()
        if existing and existing["status"] == "processing":
            try:
                updated_at = datetime.fromisoformat(existing["updated_at"])
                if updated_at.tzinfo is None:
                    updated_at = updated_at.replace(tzinfo=TZ)
                stale = now() - updated_at.astimezone(TZ) > timedelta(minutes=30)
            except (TypeError, ValueError):
                stale = True
            if not stale:
                return False
            c.execute(
                "UPDATE trend_post_generation SET status='failed',error=?,updated_at=? "
                "WHERE owner_user_id=? AND trend_id=? AND status='processing'",
                ("Previous generation stopped before completion.", timestamp, str(user_id), int(trend_id)),
            )
        claimed = c.execute(
            "INSERT INTO trend_post_generation(owner_user_id,trend_id,status,updated_at) VALUES(?,?,'processing',?) "
            "ON CONFLICT(owner_user_id,trend_id) DO UPDATE SET status='processing',error=NULL,updated_at=excluded.updated_at "
            "WHERE trend_post_generation.status!='processing'",
            (str(user_id), int(trend_id), timestamp),
        )
    return claimed.rowcount == 1


def finish_trend_generation(user_id, trend_id, *, post_id=None, error=None, connection=None):
    status = "completed" if post_id is not None else "failed"
    params = (
        status, post_id, str(error)[:1000] if error else None, now().isoformat(),
        str(user_id), int(trend_id),
    )
    sql = (
        "UPDATE trend_post_generation SET status=?,post_id=?,error=?,updated_at=? "
        "WHERE owner_user_id=? AND trend_id=? AND status='processing'"
    )
    if connection is not None:
        connection.execute(sql, params)
    else:
        with connect() as c:
            c.execute(sql, params)


def update_daily_generation_run(run_date, user_id, token, status, generated_count, error=None):
    run_key = f"{run_date}:{user_id}"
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
                run_key, token,
            ),
        )
    return result.rowcount == 1


def count_daily_generated(run_date, user_id):
    with connect() as c:
        rows = c.execute(
            """
            SELECT image_path
            FROM posts
            WHERE substr(created_at,1,10)=?
              AND owner_user_id=?
              AND caption IS NOT NULL AND TRIM(caption)!=''
            """,
            (run_date, user_id),
        ).fetchall()
    return sum(1 for row in rows if _post_image_is_valid(row["image_path"]))


def daily_image_generation_status(user_id):
    run_date = now().date().isoformat()
    baseline = count_daily_generated(run_date, user_id)
    with connect() as c:
        lock_clause = " FOR UPDATE" if USE_POSTGRES else ""
        row = c.execute(
            """SELECT generated_count,reserved_count
               FROM daily_image_generation_usage
               WHERE owner_user_id=? AND run_date=?""" + lock_clause,
            (str(user_id), run_date),
        ).fetchone()
    generated = max(baseline, int(row["generated_count"]) if row else 0)
    reserved = int(row["reserved_count"]) if row else 0
    image_provider = cloudflare_image_status()
    with connect() as c:
        provider_error = c.execute(
            "SELECT value FROM automation_state WHERE key='cloudflare_image_error'"
        ).fetchone()
    return {
        "date": run_date,
        "target": DAILY_IMAGE_LIMIT,
        "generated": generated,
        "reserved": reserved,
        "remaining": max(0, DAILY_IMAGE_LIMIT - generated - reserved),
        **image_provider,
        "error": provider_error["value"] if provider_error else None,
    }


def reserve_daily_image_generation(user_id, count=1):
    """Atomically reserve capacity so concurrent generators cannot exceed 15."""
    count = int(count)
    if count < 1:
        raise ValueError("Image reservation count must be positive.")
    run_date = now().date().isoformat()
    baseline = count_daily_generated(run_date, user_id)
    timestamp = now().isoformat()
    with connect() as c:
        if not USE_POSTGRES:
            c.execute("BEGIN IMMEDIATE")
        c.execute(
            """INSERT INTO daily_image_generation_usage(
                   owner_user_id,run_date,generated_count,reserved_count,updated_at
               ) VALUES(?,?,?,0,?) ON CONFLICT(owner_user_id,run_date) DO NOTHING""",
            (str(user_id), run_date, baseline, timestamp),
        )
        if USE_POSTGRES:
            row = c.execute(
                """SELECT generated_count,reserved_count
                   FROM daily_image_generation_usage
                   WHERE owner_user_id=? AND run_date=? FOR UPDATE""",
                (str(user_id), run_date),
            ).fetchone()
        else:
            row = c.execute(
                """SELECT generated_count,reserved_count
                   FROM daily_image_generation_usage
                   WHERE owner_user_id=? AND run_date=?""",
                (str(user_id), run_date),
            ).fetchone()
        generated = max(baseline, int(row["generated_count"]))
        reserved = int(row["reserved_count"])
        if generated + reserved + count > DAILY_IMAGE_LIMIT:
            raise RuntimeError(
                f"Daily image limit reached ({generated + reserved}/{DAILY_IMAGE_LIMIT})."
            )
        c.execute(
            """UPDATE daily_image_generation_usage
               SET generated_count=?,reserved_count=?,updated_at=?
               WHERE owner_user_id=? AND run_date=?""",
            (generated, reserved + count, timestamp, str(user_id), run_date),
        )
    return run_date


def complete_daily_image_generation(user_id, run_date, reserved_count=1, succeeded=0):
    reserved_count, succeeded = int(reserved_count), int(succeeded)
    with connect() as c:
        if not USE_POSTGRES:
            c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            """SELECT generated_count,reserved_count
               FROM daily_image_generation_usage
               WHERE owner_user_id=? AND run_date=?""",
            (str(user_id), run_date),
        ).fetchone()
        if not row:
            return
        c.execute(
            """UPDATE daily_image_generation_usage
               SET generated_count=?,reserved_count=?,updated_at=?
               WHERE owner_user_id=? AND run_date=?""",
            (
                int(row["generated_count"]) + succeeded,
                max(0, int(row["reserved_count"]) - reserved_count),
                now().isoformat(),
                str(user_id),
                run_date,
            ),
        )
    if succeeded > 0:
        _invalidate_dashboard_cache(str(user_id))


def _image_reference_key(value):
    value = str(value or "").strip()
    parsed = urlsplit(value)
    if parsed.scheme and parsed.netloc:
        return f"url:{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path}"
    filename = Path(parsed.path or value).name
    return f"path:{filename.casefold()}" if filename else ""


def _image_signatures(image_path):
    image_path = str(image_path or "").strip()
    if not image_path:
        return set()

    signatures = set()
    reference = _image_reference_key(image_path)
    if reference:
        signatures.add(reference)

    if image_path.startswith(("http://", "https://")):
        return signatures
    if image_path.startswith("/media/"):
        local_path = OUTPUTS / Path(image_path).name
    else:
        local_path = Path(image_path)
        if not local_path.is_file():
            local_path = OUTPUTS / local_path.name
    if local_path.is_file():
        digest = hashlib.sha256()
        with local_path.open("rb") as image_file:
            for chunk in iter(lambda: image_file.read(64 * 1024), b""):
                digest.update(chunk)
        signatures.add(f"sha256:{digest.hexdigest()}")
    return signatures


def _post_image_is_valid(image_path):
    image_path = str(image_path or "").strip()
    if image_path.startswith("https://"):
        parsed = urlsplit(image_path)
        return bool(parsed.netloc)
    if image_path.startswith("http://"):
        return False
    if image_path.startswith("/media/"):
        filename = image_path[len("/media/"):]
        if not filename or Path(filename).name != filename:
            return False
        path = OUTPUTS / filename
    elif image_path:
        path = Path(image_path)
        if not path.is_file():
            path = OUTPUTS / path.name
    else:
        return False
    if not path.is_file():
        try:
            media_storage.ensure_local(path, OUTPUTS)
        except Exception:
            logger.exception("Post image restore from PostgreSQL failed")
    try:
        with Image.open(path) as image:
            image.verify()
        return True
    except (OSError, UnidentifiedImageError, ValueError):
        return False


def _used_image_signatures(user_id, exclude_post_id=None):
    with connect() as c:
        if user_id:
            if exclude_post_id is None:
                posts = c.execute(
                    "SELECT image_path FROM posts WHERE owner_user_id=?",
                    (user_id,),
                ).fetchall()
            else:
                posts = c.execute(
                    "SELECT image_path FROM posts WHERE owner_user_id=? AND id!=?",
                    (user_id, exclude_post_id),
                ).fetchall()
            suggestions = c.execute(
                "SELECT image_path FROM suggested_posts WHERE owner_user_id=?",
                (user_id,),
            ).fetchall()
        else:
            posts = c.execute("SELECT image_path FROM posts").fetchall()
            suggestions = c.execute("SELECT image_path FROM suggested_posts").fetchall()

    signatures = set()
    for row in (*posts, *suggestions):
        image_path = str(row["image_path"] or "").strip()
        if image_path:
            signatures.add(image_path)
        signatures.update(_image_signatures(row["image_path"]))
    return signatures


def _generate_draft_assets_unmetered(
    topic, source, excluded_images=None, exclude_post_id=None, user_id=None
):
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
        if user_id and exclude_post_id is None:
            duplicate = c.execute(
                """
                SELECT id FROM posts
                WHERE owner_user_id=? AND LOWER(TRIM(caption))=LOWER(TRIM(?))
                LIMIT 1
                """,
                (user_id, caption),
            ).fetchone()
        elif user_id:
            duplicate = c.execute(
                """
                SELECT id FROM posts
                WHERE owner_user_id=? AND LOWER(TRIM(caption))=LOWER(TRIM(?))
                  AND id!=?
                LIMIT 1
                """,
                (user_id, caption, exclude_post_id),
            ).fetchone()
        elif exclude_post_id is None:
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

    used_images = _used_image_signatures(user_id, exclude_post_id)
    image_exclusions = set(excluded_images or ())
    for excluded_image in image_exclusions:
        used_images.update(_image_signatures(excluded_image))

    image = None
    for _ in range(3):
        candidate = create_post_image(
            image_prompt,
            topic,
            excluded_images=image_exclusions | used_images,
        )
        if not candidate:
            raise RuntimeError("Image generation returned no image.")
        candidate = str(candidate)
        if candidate.startswith("http://"):
            raise RuntimeError("Generated image URL must use HTTPS.")
        if candidate.startswith("https://"):
            candidate = persist_image(candidate)
        if not _post_image_is_valid(candidate):
            raise RuntimeError("Generated image is missing, invalid, or cannot be processed.")
        candidate_signatures = _image_signatures(candidate)
        if not candidate_signatures.intersection(used_images):
            image = candidate
            break
        image_exclusions.add(candidate)
        used_images.update(candidate_signatures)
    if not image:
        raise RuntimeError("No new unique image was available after 3 generation attempts.")

    included = hashtags_in_caption(caption)
    hashtags = [tag for tag in hashtags if tag.casefold() not in included]
    return {
        "caption": caption,
        "hashtags": hashtags,
        "image_path": f"/media/{Path(image).name}",
    }


def generate_draft_assets(
    topic, source, excluded_images=None, exclude_post_id=None, user_id=None,
    enforce_limit=False,
):
    if not user_id or not enforce_limit:
        return _generate_draft_assets_unmetered(
            topic, source, excluded_images, exclude_post_id, user_id
        )
    run_date = reserve_daily_image_generation(user_id)
    succeeded = False
    try:
        draft = _generate_draft_assets_unmetered(
            topic, source, excluded_images, exclude_post_id, user_id
        )
        succeeded = True
        with connect() as c:
            c.execute("DELETE FROM automation_state WHERE key='cloudflare_image_error'")
        return draft
    except Exception as exc:
        message = str(exc)
        if any(word in message.casefold() for word in ("quota", "rate limited", "exceeded")):
            with connect() as c:
                c.execute(
                    "INSERT INTO automation_state(key,value,updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                    ("cloudflare_image_error", message[:500], now().isoformat()),
                )
        raise
    finally:
        complete_daily_image_generation(
            user_id,
            run_date,
            reserved_count=1,
            succeeded=1 if succeeded else 0,
        )


def _used_unsplash_photo_ids(user_id):
    with connect() as c:
        rows = c.execute(
            """
            SELECT image_source_id FROM suggested_posts
            WHERE owner_user_id=? AND image_source_id IS NOT NULL
            """,
            (user_id,),
        ).fetchall()
    return {
        str(row["image_source_id"])
        for row in rows
        if str(row["image_source_id"] or "").strip()
    }


def generate_suggestion_assets(topic, source, analysis, user_id, variation_index=0):
    creative_angles = (
        "a practical how-to with clear visual steps",
        "a people-centered editorial story",
        "a concise myth-versus-fact treatment",
        "a behind-the-scenes or process-led perspective",
        "a product or service benefit shown in everyday context",
    )
    context = "\n".join((
        prompt_context(analysis),
        "Creative angle for this suggestion: "
        + creative_angles[variation_index % len(creative_angles)]
        + ".",
        "Historical visual-style performance is not available; treat this as "
        "a fresh creative experiment rather than a proven visual pattern.",
    ))
    generated = generate_post(
        topic,
        source or "",
        recommendation_context=context,
    )
    if not isinstance(generated, dict):
        raise RuntimeError("AI returned invalid suggested post content.")

    suggested_topic = str(generated.get("suggested_topic", "")).strip()
    caption = deduplicate_caption_hashtags(
        str(generated.get("caption", "")).strip()
    )
    hashtags = normalize_hashtags(generated.get("hashtags", []))
    image_prompt = str(generated.get("image_prompt", "")).strip()
    content_category = str(generated.get("content_category", "")).strip()
    visual_style = str(generated.get("visual_style", "")).strip()
    recommendation_reason = str(generated.get("recommendation_reason", "")).strip()
    reach_potential = str(generated.get("reach_potential", "")).strip()
    if not suggested_topic or not caption or not image_prompt or not hashtags:
        raise RuntimeError("AI returned incomplete suggested post content.")
    if hashtags_in_caption(caption):
        raise RuntimeError("AI placed hashtags in the caption instead of returning them separately.")
    if not content_category or not visual_style or not recommendation_reason:
        raise RuntimeError("AI returned incomplete recommendation details.")
    if reach_potential not in ("High", "Moderate", "Experimental"):
        raise RuntimeError("AI returned an invalid predicted reach potential.")

    with connect() as c:
        duplicate = c.execute(
            """
            SELECT id FROM posts
            WHERE owner_user_id=? AND LOWER(TRIM(caption))=LOWER(TRIM(?))
            UNION ALL
            SELECT id FROM suggested_posts
            WHERE owner_user_id=? AND LOWER(TRIM(caption))=LOWER(TRIM(?))
            LIMIT 1
            """,
            (user_id, caption, user_id, caption),
        ).fetchone()
    if duplicate:
        raise RuntimeError("AI returned a caption already used by this account.")

    # Recommendation images use the same free Cloudflare-only provider and
    # persistent per-account daily quota as ordinary generated drafts.
    run_date = reserve_daily_image_generation(user_id)
    succeeded = False
    try:
        image_path = create_post_image(image_prompt, suggested_topic)
        if not image_path or not _post_image_is_valid(image_path):
            raise RuntimeError("Cloudflare returned a missing or invalid suggested image.")
        image_path = f"/media/{Path(image_path).name}"
        succeeded = True
        with connect() as c:
            c.execute("DELETE FROM automation_state WHERE key='cloudflare_image_error'")
    except Exception as exc:
        message = str(exc)
        if any(word in message.casefold() for word in ("quota", "rate limited", "exceeded")):
            with connect() as c:
                c.execute(
                    "INSERT INTO automation_state(key,value,updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                    ("cloudflare_image_error", message[:500], now().isoformat()),
                )
        raise
    finally:
        complete_daily_image_generation(
            user_id, run_date, reserved_count=1, succeeded=1 if succeeded else 0
        )

    included = hashtags_in_caption(caption)
    hashtags = [tag for tag in hashtags if tag.casefold() not in included]
    return {
        "suggested_topic": suggested_topic,
        "caption": caption,
        "hashtags": hashtags,
        "image_path": image_path,
        "image_source_id": None,
        "photographer_name": None,
        "photographer_url": None,
        "image_source_url": None,
        "content_category": content_category,
        "visual_style": visual_style,
        "recommendation_reason": recommendation_reason,
        "ai_reach_potential": reach_potential,
    }


# --------------------------------------------------
# AUTOMATIC SCHEDULING
# --------------------------------------------------

_SCHEDULE_WINDOWS = {
    0: [(14, 16), (19, 21)],  # Monday
    1: [(13, 19)],             # Tuesday
    2: [(12, 14), (18, 21)],  # Wednesday
    3: [(7, 9), (12, 14)],    # Thursday
    4: [(17, 21)],             # Friday
    5: [(17, 21)],             # Saturday
    6: [(17, 21)],             # Sunday
}
_SCHEDULE_METRIC_FIELDS = (
    "reach", "impressions", "views", "total_interactions",
    "likes", "comments", "shares", "saved",
)


def _schedule_datetime(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TZ)
    return parsed.astimezone(TZ)


def _schedule_performance_records(user_id):
    with connect() as c:
        row = c.execute(
            """
            SELECT posts_json FROM instagram_performance_cache
            WHERE owner_user_id=?
            """,
            (user_id,),
        ).fetchone()
    if not row:
        return []
    try:
        records = json.loads(row["posts_json"])
    except (TypeError, ValueError):
        log(
            "schedule_performance_cache_invalid",
            "Stored Instagram performance data is invalid.",
            user_id,
        )
        return []
    return records if isinstance(records, list) else []


def _schedule_record_performance(records):
    maxima = {}
    engagement_rates = []
    for record in records:
        if not isinstance(record, dict):
            engagement_rates.append(None)
            continue
        for field in _SCHEDULE_METRIC_FIELDS:
            value = record.get(field)
            if (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value)
                and value >= 0
            ):
                maxima[field] = max(maxima.get(field, 0), value)
        reach = record.get("reach")
        interactions = record.get("total_interactions")
        if interactions is None and all(
            isinstance(record.get(field), (int, float))
            and not isinstance(record.get(field), bool)
            and math.isfinite(record[field])
            and record[field] >= 0
            for field in ("likes", "comments", "shares", "saved")
        ):
            interactions = sum(
                record[field] for field in ("likes", "comments", "shares", "saved")
            )
        if (
            isinstance(reach, (int, float))
            and not isinstance(reach, bool)
            and math.isfinite(reach)
            and reach > 0
            and isinstance(interactions, (int, float))
            and not isinstance(interactions, bool)
            and math.isfinite(interactions)
            and interactions >= 0
        ):
            engagement_rates.append(interactions / reach)
        else:
            engagement_rates.append(None)
    maximum_engagement_rate = max(
        (rate for rate in engagement_rates if rate is not None),
        default=0,
    )

    scored = []
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            continue
        observed = []
        for field in _SCHEDULE_METRIC_FIELDS:
            value = record.get(field)
            maximum = maxima.get(field, 0)
            if (
                maximum > 0
                and isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value)
                and value >= 0
            ):
                observed.append(math.log1p(value) / math.log1p(maximum))
        engagement_rate = engagement_rates[index]
        if maximum_engagement_rate > 0 and engagement_rate is not None:
            observed.append(engagement_rate / maximum_engagement_rate)
        if not observed:
            continue
        published_at = _schedule_datetime(record.get("published_at"))
        if published_at is None:
            continue
        score = sum(observed) / len(observed)
        scored.append((record, published_at, score))
    return scored


def _schedule_uses_historical_performance(user_id):
    return bool(
        _schedule_record_performance(
            _schedule_performance_records(user_id)
        )
    )


def _schedule_content_relevance(post, record):
    def value(item, key):
        if item is None:
            return ""
        try:
            return str(item[key] or "")
        except (KeyError, IndexError, TypeError):
            return ""

    post_category = value(post, "category").strip().casefold()
    record_category = str(record.get("category") or "").strip().casefold()
    category_match = bool(post_category and post_category == record_category)

    post_text = " ".join(
        value(post, field)
        for field in ("topic", "caption", "hashtags")
    )
    record_text = " ".join(
        str(record.get(field) or "")
        for field in ("topic", "category", "hashtags")
    )
    post_tokens = set(re.findall(r"[a-z0-9]+", post_text.casefold()))
    record_tokens = set(re.findall(r"[a-z0-9]+", record_text.casefold()))
    overlap = (
        len(post_tokens & record_tokens) / len(post_tokens | record_tokens)
        if post_tokens and record_tokens
        else 0
    )
    return 1.0 + (0.8 if category_match else 0) + (0.7 * overlap)


def _fallback_slot_score(slot):
    hour = slot.hour + slot.minute / 60
    if 17 <= hour < 21:
        return 0.9
    if 11 <= hour < 17:
        return 0.8
    if 7 <= hour < 11:
        return 0.72
    return 0.62


def _slot_score(slot, post, performance):
    score = _fallback_slot_score(slot)
    if not performance:
        return score

    weighted_score = 0.0
    reference_weight = 0.0
    for record, published_at, performance_score in performance:
        relevance = _schedule_content_relevance(post, record)
        hour_distance = abs(
            (slot.hour + slot.minute / 60)
            - (published_at.hour + published_at.minute / 60)
        )
        hour_distance = min(hour_distance, 24 - hour_distance)
        day_weight = 1.0 if slot.weekday() == published_at.weekday() else 0.15
        time_weight = math.exp(-hour_distance / 2.5)
        weight = relevance * day_weight * time_weight
        weighted_score += performance_score * weight
        reference_weight += relevance
    if not reference_weight:
        return score
    return (0.25 * score) + (0.75 * weighted_score / reference_weight)


def _candidate_slot_times(day, performance):
    times = set()
    for start_hour, end_hour in _SCHEDULE_WINDOWS[day.weekday()]:
        for hour in range(start_hour, end_hour):
            times.update((hour * 60, hour * 60 + 30))

    for _, published_at, _ in performance:
        if not 7 <= published_at.hour < 23:
            continue
        nearest_half_hour = (
            published_at.hour * 60
            + (30 if published_at.minute >= 30 else 0)
        )
        for minute_of_day in (
            nearest_half_hour - 30,
            nearest_half_hour,
            nearest_half_hour + 30,
        ):
            if 7 * 60 <= minute_of_day < 23 * 60:
                times.add(minute_of_day)
    return sorted(times)


def next_schedule_slots(count, user_id, post=None):
    if count <= 0:
        return []

    current = now()
    minimum_gap = timedelta(minutes=MIN_SCHEDULE_GAP_MINUTES)
    performance_records = _schedule_performance_records(user_id)
    performance = _schedule_record_performance(performance_records)
    with connect() as c:
        rows = c.execute(
            """
            SELECT scheduled_at, recommended_at, status
            FROM posts
            WHERE status IN (
                'scheduled','pending_approval','approved','publishing','published'
            )
              AND owner_user_id=?
            """,
            (user_id,),
        ).fetchall()

    used = set()
    daily_counts = {}
    max_existing_offset = 0
    for row in rows:
        scheduled = _schedule_datetime(row["scheduled_at"])
        if scheduled is not None:
            used.add(scheduled)
            offset = (scheduled.date() - current.date()).days
            if offset >= 0:
                max_existing_offset = max(max_existing_offset, offset)
                if row["status"] in ("scheduled", "approved", "publishing"):
                    day_key = scheduled.date()
                    daily_counts[day_key] = daily_counts.get(day_key, 0) + 1
        recommended = _schedule_datetime(row["recommended_at"])
        if recommended is not None:
            used.add(recommended)

    slots = []
    day_offset = 0
    calendar_post_times = (7 * 60, 8 * 60, 9 * 60, 10 * 60 + 30,
                           12 * 60, 13 * 60 + 30, 15 * 60, 17 * 60,
                           19 * 60, 21 * 60)
    use_calendar_post_times = not post or post.get("post_type") != "reel"
    horizon = max(365, max_existing_offset + count * 2 + 30)
    chooser = random.SystemRandom()
    while len(slots) < count and day_offset < horizon:
        day = (current + timedelta(days=day_offset)).date()
        daily_target = 10 if use_calendar_post_times else (4 if day_offset == 0 else 3)
        occupancy = daily_counts.get(day, 0)
        while len(slots) < count and occupancy < daily_target:
            candidates = []
            candidate_times = (
                calendar_post_times
                if (use_calendar_post_times and not performance)
                else _candidate_slot_times(day, performance)
            )
            for minute_of_day in candidate_times:
                slot = datetime(
                    day.year,
                    day.month,
                    day.day,
                    minute_of_day // 60,
                    minute_of_day % 60,
                    tzinfo=TZ,
                )
                if slot <= current + timedelta(minutes=10):
                    continue
                if any(abs((slot - scheduled).total_seconds()) < minimum_gap.total_seconds()
                       for scheduled in used):
                    continue

                score = _slot_score(slot, post, performance)
                if any(
                    scheduled.date() != slot.date()
                    and abs((scheduled.date() - slot.date()).days) <= 2
                    and scheduled.hour == slot.hour
                    and scheduled.minute == slot.minute
                    for scheduled in used
                ):
                    score *= 0.85
                candidates.append((slot, score))

            if not candidates:
                break
            best_score = max(score for _, score in candidates)
            threshold = best_score - max(0.02, abs(best_score) * 0.05)
            preferred = [
                slot for slot, score in candidates if score >= threshold
            ]
            selected = chooser.choice(preferred)
            slots.append(selected)
            used.add(selected)
            occupancy += 1
            daily_counts[day] = occupancy
        day_offset += 1

    return slots


def schedule_approved_pending():
    """Assign persisted approved posts to newly available configured slots."""
    with connect() as c:
        pending = c.execute(
            "SELECT id,owner_user_id,topic,caption,hashtags FROM posts "
            "WHERE status='approved' AND scheduled_at IS NULL AND approved_at IS NOT NULL "
            "AND rejected_at IS NULL AND owner_user_id IS NOT NULL ORDER BY approved_at,id"
        ).fetchall()
    scheduled_count = 0
    for item in pending:
        try:
            slots = next_schedule_slots(1, item["owner_user_id"], post=dict(item))
            if not slots:
                continue
            selected = slots[0].astimezone(TZ).isoformat()
            with connect() as c:
                overlap = c.execute(
                    "SELECT id FROM posts WHERE id!=? AND owner_user_id=? "
                    "AND scheduled_at=? AND status IN ('approved','scheduled','publishing') LIMIT 1",
                    (item["id"], item["owner_user_id"], selected),
                ).fetchone()
                if overlap:
                    continue
                changed = c.execute(
                    "UPDATE posts SET status='scheduled',scheduled_at=?,recommended_at=?,error=NULL,explicitly_scheduled=1 "
                    "WHERE id=? AND owner_user_id=? AND status='approved' AND scheduled_at IS NULL "
                    "AND approved_at IS NOT NULL AND rejected_at IS NULL",
                    (selected, selected, item["id"], item["owner_user_id"]),
                )
            if changed.rowcount == 1:
                scheduled_count += 1
                log("post_scheduled", f"Approved post #{item['id']} scheduled for {selected}", item["owner_user_id"])
        except Exception as exc:
            log("post_schedule_retry_error", f"Post #{item['id']}: {str(exc)[:500]}", item["owner_user_id"])
    return scheduled_count


# --------------------------------------------------
# DAILY SUCCESSFUL POST GENERATION
# --------------------------------------------------

def _daily_generation_completed(run_date, user_id):
    with connect() as c:
        run = c.execute(
            "SELECT status FROM daily_generation_runs WHERE run_date=?",
            (f"{run_date}:{user_id}",),
        ).fetchone()
    return bool(run and run["status"] == "complete")


def autopilot():
    """Legacy explicit trigger; it only generates post drafts for each owner."""
    for user_id in authenticated_account_user_ids():
        _autopilot_for_user(user_id)


def recover_technology_generation():
    """Retained for compatibility; background generation recovery is disabled."""
    return None


def _autopilot_for_user(user_id):
    if not acquire_process_lock():
        log("autopilot", "Another process is already running.")
        return

    run_date = now().date().isoformat()
    run_token = None
    created = 0
    existing = 0
    failed = 0
    attempts = 0
    permanent_error = None

    try:
        run_token = claim_daily_generation_run(run_date, user_id)
        if not run_token:
            log("autopilot_skipped", f"Daily generation for {run_date} is already complete or running.", user_id)
            return

        log(
            "autopilot_started",
            f"Daily draft run started for {run_date}; target={DAILY_TARGET}.",
            user_id,
        )

        try:
            discover_and_store()
        except Exception as exc:
            log("trend_discovery_error", str(exc), user_id)

        recent_after = (now() - timedelta(hours=48)).isoformat()
        with connect() as c:
            existing_rows_today = c.execute(
                """
                SELECT image_path
                FROM posts
                WHERE substr(created_at,1,10)=?
                  AND owner_user_id=?
                  AND caption IS NOT NULL
                  AND TRIM(caption)!=''
                """,
                (run_date, user_id)
            ).fetchall()

            trends = [dict(row) for row in c.execute("""
                SELECT *
                FROM trends
                WHERE discovered_at>=?
                ORDER BY discovered_at DESC,id DESC
                LIMIT 300
            """, (recent_after,)).fetchall()]
            trends = diversify_topics(filter_software_it_topics(trends), limit=150)

            existing_rows = c.execute(
                "SELECT topic,caption,image_path FROM posts WHERE owner_user_id=?",
                (user_id,),
            ).fetchall()

        existing = sum(
            1 for row in existing_rows_today
            if _post_image_is_valid(row["image_path"])
        )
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
            update_daily_generation_run(run_date, user_id, run_token, "complete", existing)
            log("autopilot", "Daily generation target already met.", user_id)
            return

        candidates = []
        seen_topics = set(existing_topics)
        for trend in trends:
            topic = str(trend["topic"] or "").strip()
            key = topic.casefold()
            if not topic or key in seen_topics or not valid_article_url(trend.get("url")):
                continue
            seen_topics.add(key)
            candidates.append(trend)

        for trend in candidates:
            if created >= needed or attempts >= MAX_GENERATION_ATTEMPTS:
                break
            trend_id = trend.get("id")
            if not trend_id or not claim_trend_generation(user_id, trend_id):
                continue
            attempts += 1
            update_daily_generation_run(run_date, user_id, run_token, "running", existing + created)

            try:
                topic = str(trend["topic"]).strip()
                source_context = "\n".join(part for part in (
                    str(trend.get("source") or "").strip(),
                    f"Article summary: {str(trend.get('summary') or '').strip()}" if trend.get("summary") else "",
                    f"Original article URL: {str(trend.get('url') or '').strip()}" if trend.get("url") else "",
                ) if part)
                draft = generate_draft_assets(
                    topic,
                    source_context,
                    excluded_images=existing_images,
                    user_id=user_id,
                    enforce_limit=True,
                )

                with connect() as c:
                    inserted = c.execute(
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
                            generation_attempt,
                            owner_user_id
                        )
                        VALUES(?,?,?,?,?, ?,NULL,?,?,NULL,?,?) RETURNING id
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
                            attempts,
                            user_id,
                        )
                    )
                    post_id = inserted.fetchone()["id"]
                    finish_trend_generation(user_id, trend_id, post_id=post_id, connection=c)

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

                update_daily_generation_run(run_date, user_id, run_token, "running", existing + created)

                log(
                    "autopilot_post_created",
                    f"Post {created}/{needed}: {topic}",
                    user_id,
                )

            except Exception as exc:
                failed += 1
                finish_trend_generation(user_id, trend_id, error=exc)

                log(
                    "autopilot_post_error",
                    f"Attempt {attempts}/{MAX_GENERATION_ATTEMPTS}: {exc}",
                    user_id,
                )
                message = str(exc).casefold()
                provider_status = getattr(exc, "status_code", None)
                if provider_status is None:
                    match = re.search(r"\bHTTP\s+(\d{3})\b", str(exc), re.IGNORECASE)
                    provider_status = int(match.group(1)) if match else None
                if (getattr(exc, "permanent", False)
                        or provider_status in (400, 401, 403, 404, 422)):
                    log("image_generation_permanent_error", str(exc)[:500], user_id)
                    permanent_error = str(exc)[:900]
                    break
                if "daily image limit" in message:
                    permanent_error = str(exc)[:900]
                    log("image_generation_paused", str(exc)[:500], user_id)
                    break
                if ("quota" in message or "rate limited" in message
                        or "ai api" in message or "cloudflare" in message
                        or provider_status in (429, 500, 502, 503, 504)):
                    log("image_generation_paused", str(exc)[:500], user_id)
                    break

        complete = existing + created >= DAILY_TARGET
        run_status = "complete" if complete else "failed" if permanent_error else "incomplete"
        run_error = None if complete else (
            f"permanent: {permanent_error}" if permanent_error
            else f"Generated {existing + created} of {DAILY_TARGET} technology drafts."
        )
        update_daily_generation_run(
            run_date, user_id,
            run_token,
            run_status,
            existing + created,
            run_error,
        )
        log(
            "autopilot_completed",
            (
                f"Created={created}, failed={failed}, "
                f"attempts={attempts}, target={DAILY_TARGET}"
            ),
            user_id,
        )

        if not complete:
            log(
                "daily_target_incomplete",
                f"Generated {existing + created}/{DAILY_TARGET} technology drafts. "
                + ("This run is paused until the next daily quota reset." if permanent_error
                   else "A scheduled recovery run will retry."),
                user_id,
            )

    except Exception as exc:
        if run_token:
            try:
                update_daily_generation_run(run_date, user_id, run_token, "failed", existing + created, exc)
            except Exception as update_error:
                log("daily_run_state_error", str(update_error), user_id)
        log("autopilot_error", str(exc), user_id)

    finally:
        release_process_lock()


# --------------------------------------------------
# RENDER FREE-TIER KEEP-ALIVE PING
# --------------------------------------------------

HEALTH_PING_ENABLED = os.getenv(
    "HEALTH_PING_ENABLED", "true"
).lower() in ("1", "true", "yes", "on")


def keep_alive_ping():
    """
    Ping this service's own /api/health endpoint every 10 minutes to prevent
    Render Free-tier dynos from sleeping between requests.  When the dyno
    sleeps, APScheduler stops and scheduled Instagram posts are missed.

    The URL is derived from PUBLIC_BASE_URL so no extra env var is needed.
    If PUBLIC_BASE_URL is not set the job exits silently — it is never safe
    to skip this guard on a production deployment.
    """
    if not HEALTH_PING_ENABLED:
        return

    base = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if not base.startswith("https://"):
        logger.debug("keep_alive_ping: PUBLIC_BASE_URL not configured, skipping.")
        return
    if "vercel.app" in base.casefold():
        logger.warning(
            "keep_alive_ping: PUBLIC_BASE_URL=%s appears to be a frontend URL; "
            "set it to the backend URL (https://trendpilot-ai-2-gexk.onrender.com).",
            base,
        )
        return

    url = f"{base}/api/health"
    try:
        resp = requests.get(url, timeout=15)
        if resp.ok:
            logger.debug("keep_alive_ping: %s responded %s.", url, resp.status_code)
        else:
            logger.warning(
                "keep_alive_ping: %s returned unexpected status %s.", url, resp.status_code
            )
    except requests.RequestException as exc:
        logger.warning("keep_alive_ping: request to %s failed: %s", url, exc)


# --------------------------------------------------
# APPROVED POSTS SCHEDULED PUBLISHING
# --------------------------------------------------

def publish_due():
    current = now()
    # 15-minute stale-lock window: Render Free restarts can take 2–4 min,
    # and we need enough headroom to avoid flipping a post to 'failed' mid-publish.
    stale_before = (current - timedelta(minutes=10)).isoformat()

    with connect() as c:
        c.execute(
            """
            UPDATE posts
            SET status='failed',
                publishing_started_at=NULL,
                publish_next_attempt_at=NULL,
                error=COALESCE(
                    error,
                    'Automatic retry stopped because Instagram publishing was interrupted with an uncertain result. Check Instagram before retrying.'
                )
            WHERE status='publishing'
              AND scheduled_at IS NOT NULL
              AND owner_user_id IS NOT NULL
              AND (instagram_id IS NULL OR TRIM(instagram_id)='')
              AND (publishing_started_at IS NULL OR publishing_started_at<=?)
            """,
            (stale_before,),
        )
        c.execute(
            """UPDATE reel_suggestions SET status='failed',
               error=COALESCE(error,'Instagram publishing was interrupted; retry the approved Reel.'),
               updated_at=? WHERE status='publishing' AND linked_post_id IN
               (SELECT id FROM posts WHERE status='failed')""",
            (current.isoformat(),),
        )
        rows = c.execute(
            """
            SELECT *
            FROM posts
            WHERE status IN ('approved','scheduled')
              AND scheduled_at IS NOT NULL
              AND (publish_next_attempt_at IS NULL OR publish_next_attempt_at<=?)
              AND approved_at IS NOT NULL AND rejected_at IS NULL
              AND (explicitly_scheduled=1 OR ?=1)
              AND owner_user_id IS NOT NULL
              AND (instagram_id IS NULL OR TRIM(instagram_id)='')
            ORDER BY scheduled_at ASC
            """,
            (current.isoformat(), int(bool(AUTO_PUBLISH))),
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

            # Log missed schedules (downtime recovery).
            delay_seconds = (current - scheduled).total_seconds()
            if delay_seconds > 90:
                _log_publishing_event(
                    "scheduled_post_late",
                    f"Post #{row['id']} was due at {scheduled.isoformat()} "
                    f"({int(delay_seconds // 60)} min late); publishing now.",
                    row["owner_user_id"],
                )
                _write_publish_log(
                    row["id"], row["owner_user_id"], "recovery",
                    f"Due at {scheduled.isoformat()}, delayed {int(delay_seconds // 60)} min",
                    attempt=int(row["publish_attempts"] or 0),
                )

            # Atomic claim prevents duplicate publishing across processes.
            with connect() as c:
                updated = c.execute(
                    """
                    UPDATE posts
                    SET status='publishing',error=NULL,publishing_started_at=?,
                        publish_next_attempt_at=NULL
                    WHERE id=? AND owner_user_id=?
                      AND status IN ('approved','scheduled')
                      AND approved_at IS NOT NULL AND rejected_at IS NULL
                      AND (explicitly_scheduled=1 OR ?=1)
                      AND (publish_next_attempt_at IS NULL OR publish_next_attempt_at<=?)
                      AND (instagram_id IS NULL OR TRIM(instagram_id)='')
                    """,
                    (
                        current.isoformat(),
                        row["id"],
                        row["owner_user_id"],
                        int(bool(AUTO_PUBLISH)),
                        current.isoformat(),
                    )
                )

                if updated.rowcount != 1:
                    continue
                if row["post_type"] == "reel" and row["reel_id"]:
                    approved = c.execute(
                        "UPDATE reel_suggestions SET status='publishing',error=NULL,updated_at=? WHERE id=? AND owner_user_id=? AND status='scheduled' AND provider IN ('verified_free_ai_video','local_flux_ffmpeg_motion')",
                        (current.isoformat(), row["reel_id"], row["owner_user_id"]),
                    )
                    if approved.rowcount != 1:
                        c.execute("UPDATE posts SET status='failed',error='Reel approval is no longer active.',publishing_started_at=NULL WHERE id=? AND owner_user_id=? AND status='publishing'",
                                  (row["id"], row["owner_user_id"]))
                        continue

            try:
                with connect() as c:
                    approval = c.execute(
                        "SELECT status,approved_at,rejected_at,scheduled_at FROM posts WHERE id=? AND owner_user_id=?",
                        (row["id"], row["owner_user_id"]),
                    ).fetchone()
                if (
                    not approval or approval["status"] != "publishing"
                    or not approval["approved_at"] or approval["rejected_at"]
                    or not approval["scheduled_at"]
                    or datetime.fromisoformat(approval["scheduled_at"]) > current
                ):
                    raise RuntimeError("Approval or scheduled eligibility changed; publishing stopped.")
                if row["post_type"] == "reel" and row["reel_id"]:
                    with connect() as c:
                        approval = c.execute("SELECT status,linked_post_id,provider FROM reel_suggestions WHERE id=? AND owner_user_id=?",
                                             (row["reel_id"], row["owner_user_id"])).fetchone()
                    if not approval or not _reel_provider_is_renderable(approval["provider"]) or approval["status"] != "publishing" or int(approval["linked_post_id"] or 0) != int(row["id"]):
                        raise RuntimeError("Reel approval is no longer active; publishing was stopped.")
                account = _publish_account_for_row(row)
                _write_publish_log(
                    row["id"], row["owner_user_id"], "attempt_started",
                    f"Scheduled for {row['scheduled_at']}; ig_user={account.get('ig_user_id')}",
                    attempt=int(row["publish_attempts"] or 0) + 1,
                    ig_user_id=account.get("ig_user_id"),
                )
                media_url = (
                    signed_reel_url(row["owner_user_id"], int(row["reel_id"]))
                    if row["post_type"] == "reel" and row["reel_id"]
                    else instagram_media_url(row["owner_user_id"], Path(row["image_path"]).name)
                )
                result = publish_post(
                    dict(row),
                    access_token=account["access_token"],
                    ig_user_id=account["ig_user_id"],
                    image_url=media_url,
                )
                instagram_id = str((result or {}).get("instagram_id") or "").strip()
                if not instagram_id:
                    raise RuntimeError("Instagram returned no published media ID.")

                with connect() as c:
                    c.execute(
                        """
                        UPDATE posts
                        SET status='published',
                            instagram_id=?,
                            published_at=?,
                            error=NULL,
                            publish_attempts=0,
                            publish_next_attempt_at=NULL,
                            publishing_started_at=NULL
                        WHERE id=? AND owner_user_id=? AND status='publishing'
                        """,
                        (
                            instagram_id,
                            now().isoformat(),
                            row["id"],
                            row["owner_user_id"],
                        )
                    )
                    if row["post_type"] == "reel" and row["reel_id"]:
                        c.execute(
                            "UPDATE reel_suggestions SET status='published',instagram_id=?,updated_at=? WHERE id=? AND owner_user_id=?",
                            (instagram_id, now().isoformat(), row["reel_id"], row["owner_user_id"]),
                        )

                _log_publishing_event(
                    "scheduled_published",
                    f"Instagram post #{row['id']}",
                    row["owner_user_id"],
                )
                _write_publish_log(
                    row["id"], row["owner_user_id"], "published",
                    f"instagram_id={instagram_id}",
                    attempt=int(row["publish_attempts"] or 0) + 1,
                    ig_user_id=account.get("ig_user_id"),
                    instagram_id=instagram_id,
                )

            except Exception as exc:
                error_text = str(exc)[:1000]
                # Retry only explicit transient HTTP responses. Connection timeouts and
                # ambiguous publish results remain failed for reconciliation first.
                transient = bool(re.search(r"\((429|500|502|503|504)\)", error_text))
                attempts = int(row["publish_attempts"] or 0) + 1
                retry_at = None
                retryable = transient and attempts < 3 and not any(
                    marker in error_text.casefold()
                    for marker in ("authentication", "token", "permission", "unauthorized")
                )
                if retryable:
                    retry_at = (now() + timedelta(minutes=(2, 10)[min(attempts - 1, 1)])).isoformat()
                with connect() as c:
                    c.execute(
                        """
                        UPDATE posts
                        SET status=?,
                            error=?,
                            publish_attempts=?,
                            publish_next_attempt_at=?,
                            publishing_started_at=NULL
                        WHERE id=? AND owner_user_id=? AND status='publishing'
                        """,
                        (
                            'scheduled' if retry_at else 'failed',
                            error_text,
                            attempts,
                            retry_at,
                            row["id"],
                            row["owner_user_id"],
                        )
                    )
                    if row["post_type"] == "reel" and row["reel_id"]:
                        c.execute(
                            "UPDATE reel_suggestions SET status='failed',error=?,updated_at=? WHERE id=? AND owner_user_id=?",
                            (str(exc)[:1000], now().isoformat(), row["reel_id"], row["owner_user_id"]),
                        )

                _log_publishing_event(
                    "publish_error",
                    f"Post #{row['id']}: {exc}",
                    row["owner_user_id"],
                )
                _write_publish_log(
                    row["id"], row["owner_user_id"],
                    "retry_scheduled" if retry_at else "failed",
                    f"attempt={attempts}, retry_at={retry_at or 'none'}: {error_text}",
                    attempt=attempts,
                )

        except Exception as exc:
            log(
                "publisher_error",
                f"Post #{row['id']}: {exc}",
                row["owner_user_id"],
            )


# --------------------------------------------------
# POST SERIALIZATION
# --------------------------------------------------

def post_json(row, preserve_content=False):
    d = dict(row)
    d.pop("owner_user_id", None)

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


def _stored_media_key(value):
    """Resolve a database media reference to its path under OUTPUTS."""
    value = str(value or "").strip()
    if not value or value.startswith(("http://", "https://")):
        return None
    if value.startswith("/media/"):
        name = value[len("/media/"):]
        return name if name and Path(name).name == name else None
    candidate = Path(value)
    if not candidate.is_absolute() and candidate.name == value and value not in (".", ".."):
        return value
    try:
        return candidate.resolve().relative_to(OUTPUTS.resolve()).as_posix()
    except (OSError, ValueError):
        return None


TREND_HISTORY_RETENTION_DAYS = int(os.getenv("TREND_HISTORY_RETENTION_DAYS", "5"))
ACTIVITY_RETENTION_DAYS = int(os.getenv("ACTIVITY_RETENTION_DAYS", "20"))
STORAGE_WARN_MB = int(os.getenv("STORAGE_WARN_MB", "400"))
MEDIA_BLOBS_WARN_MB = int(os.getenv("MEDIA_BLOBS_WARN_MB", "300"))
_cleanup_lock = threading.Lock()


def _remove_ephemeral_reel_files(folder: Path) -> int:
    """Remove temporary local source.mp4 and *.wav files after final.mp4 is verified."""
    removed = 0
    if not folder.exists():
        return removed
    for path in folder.iterdir():
        if not path.is_file() or not media_storage.is_ephemeral_media(path):
            continue
        try:
            path.unlink()
            removed += 1
        except OSError:
            logger.warning("Could not remove ephemeral Reel file %s", path)
    return removed


def get_storage_usage_report() -> dict:
    """Return current storage usage metrics and warnings (read-only)."""
    report = {
        "database_bytes": 0,
        "media_blobs_count": 0,
        "media_blobs_bytes": 0,
        "trend_history_rows": 0,
        "activity_rows": 0,
        "warnings": [],
    }
    try:
        with connect() as c:
            if USE_POSTGRES:
                row = c.execute("SELECT pg_database_size(current_database()) AS bytes").fetchone()
                report["database_bytes"] = int(row["bytes"] or 0) if row else 0
            if media_storage.enabled():
                row = c.execute(
                    "SELECT COUNT(*) AS cnt, COALESCE(SUM(octet_length(content)), 0) AS bytes FROM media_blobs"
                ).fetchone()
                if row:
                    report["media_blobs_count"] = int(row["cnt"] or 0)
                    report["media_blobs_bytes"] = int(row["bytes"] or 0)
            row = c.execute("SELECT COUNT(*) AS cnt FROM trend_history").fetchone()
            report["trend_history_rows"] = int(row["cnt"] or 0) if row else 0
            row = c.execute("SELECT COUNT(*) AS cnt FROM activity").fetchone()
            report["activity_rows"] = int(row["cnt"] or 0) if row else 0
    except Exception:
        logger.exception("Could not collect storage usage report.")
        return report

    db_mb = report["database_bytes"] / (1024 * 1024)
    blobs_mb = report["media_blobs_bytes"] / (1024 * 1024)
    if db_mb >= STORAGE_WARN_MB:
        warning = f"Database size ({db_mb:.1f} MB) exceeded warning threshold ({STORAGE_WARN_MB} MB)."
        report["warnings"].append(warning)
        logger.warning("storage_warning: %s", warning)
    if blobs_mb >= MEDIA_BLOBS_WARN_MB:
        warning = f"media_blobs raw size ({blobs_mb:.1f} MB) exceeded warning threshold ({MEDIA_BLOBS_WARN_MB} MB)."
        report["warnings"].append(warning)
        logger.warning("storage_warning: %s", warning)
    return report


def cleanup_expired_media(retention=timedelta(hours=24)):
    """Remove expired local/blob media, rejected posts, and stale logs safely."""
    if not _cleanup_lock.acquire(blocking=False):
        return {
            "skipped": True,
            "blobs_deleted": 0,
            "files_deleted": 0,
            "rejected_posts_deleted": 0,
            "trend_history_deleted": 0,
            "activity_deleted": 0,
            "warnings": [],
        }
    try:
        cutoff = now() - retention
        cutoff_iso = cutoff.astimezone(timezone.utc).isoformat()
        referenced = set()
        linked_post_ids = set()
        with connect() as c:
            for row in c.execute(
                "SELECT image_path,status FROM posts WHERE image_path IS NOT NULL"
            ).fetchall():
                # A rejected draft is intentionally allowed to expire. All other post
                # states, including approval and publishing states, retain their media.
                if str(row["status"] or "").casefold() != "rejected":
                    key = _stored_media_key(row["image_path"])
                    if key:
                        referenced.add(key)
            for row in c.execute(
                "SELECT image_path,status FROM suggested_posts WHERE image_path IS NOT NULL"
            ).fetchall():
                if str(row["status"] or "").casefold() != "rejected":
                    key = _stored_media_key(row["image_path"])
                    if key:
                        referenced.add(key)
            reel_rows = c.execute(
                """SELECT status,linked_post_id,video_path,voiceover_path,subtitles_path,final_video_path,
                          thumbnail_path,scenes_json FROM reel_suggestions"""
            ).fetchall()
            protected_reel_states = {
                "processing", "awaiting_video", "ready_for_review", "approved",
                "scheduled", "publishing", "published", "pending_publishing",
            }
            for row in reel_rows:
                if row["linked_post_id"] is not None:
                    linked_post_ids.add(int(row["linked_post_id"]))
                if str(row["status"] or "").casefold() not in protected_reel_states:
                    continue
                for field in ("video_path", "voiceover_path", "subtitles_path",
                              "final_video_path", "thumbnail_path"):
                    key = _stored_media_key(row[field])
                    if key and not media_storage.is_ephemeral_media(key):
                        referenced.add(key)
                try:
                    scenes = json.loads(row["scenes_json"] or "[]")
                except (TypeError, ValueError):
                    scenes = []
                for scene in scenes if isinstance(scenes, list) else []:
                    if isinstance(scene, dict):
                        key = _stored_media_key(scene.get("image_path"))
                        if key and not media_storage.is_ephemeral_media(key):
                            referenced.add(key)

        expired_keys = []
        if media_storage.enabled():
            # Preserve legacy local files only when a live database row still points
            # to them. Unreferenced cache files and ephemeral files never get copied into PostgreSQL.
            for key in referenced:
                if media_storage.is_ephemeral_media(key):
                    continue
                path = OUTPUTS / key
                if path.is_file():
                    try:
                        media_storage.store_file(path, OUTPUTS)
                    except Exception:
                        logger.exception("Could not backfill referenced media %s", key)
            with connect() as c:
                rows = c.execute(
                    "SELECT key,updated_at FROM media_blobs WHERE updated_at<?",
                    (cutoff_iso,),
                ).fetchall()
            for row in rows:
                key = str(row["key"] or "")
                if key and (key not in referenced or media_storage.is_ephemeral_media(key)):
                    expired_keys.append(key)
        deleted_blobs = 0
        try:
            deleted_blobs = media_storage.delete_keys(expired_keys)
        except Exception:
            logger.exception("Could not delete expired media blobs.")

        deleted_files = 0
        if OUTPUTS.exists():
            for path in OUTPUTS.rglob("*"):
                if not path.is_file():
                    continue
                try:
                    key = path.resolve().relative_to(OUTPUTS.resolve()).as_posix()
                    modified = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
                    if key not in referenced and modified < cutoff.astimezone(timezone.utc):
                        path.unlink()
                        deleted_files += 1
                except (OSError, ValueError):
                    logger.exception("Could not clean expired media file %s", path)

        rejected_posts_deleted = 0
        try:
            with connect() as c:
                for ref_sql in (
                    "SELECT post_id FROM trend_post_generation WHERE post_id IS NOT NULL",
                    "SELECT post_id FROM publish_logs WHERE post_id IS NOT NULL",
                ):
                    for ref_row in c.execute(ref_sql).fetchall():
                        if ref_row["post_id"] is not None:
                            linked_post_ids.add(int(ref_row["post_id"]))
                rejected_rows = c.execute(
                    "SELECT id FROM posts WHERE lower(status)='rejected' AND created_at<?",
                    (cutoff_iso,),
                ).fetchall()
                to_delete = [int(r["id"]) for r in rejected_rows if int(r["id"]) not in linked_post_ids]
                for post_id in to_delete:
                    res = c.execute("DELETE FROM posts WHERE id=? AND lower(status)='rejected'", (post_id,))
                    rejected_posts_deleted += max(0, int(res.rowcount or 0))
        except Exception:
            logger.exception("Could not clean expired rejected posts.")

        trend_history_deleted = 0
        try:
            trend_cutoff = (now() - timedelta(days=max(1, TREND_HISTORY_RETENTION_DAYS))).astimezone(timezone.utc).isoformat()
            with connect() as c:
                res = c.execute("DELETE FROM trend_history WHERE discovered_at<?", (trend_cutoff,))
                trend_history_deleted = max(0, int(res.rowcount or 0))
        except Exception:
            logger.exception("Could not prune trend_history.")

        activity_deleted = 0
        try:
            activity_cutoff = (now() - timedelta(days=max(1, ACTIVITY_RETENTION_DAYS))).astimezone(timezone.utc).isoformat()
            with connect() as c:
                res = c.execute("DELETE FROM activity WHERE created_at<?", (activity_cutoff,))
                activity_deleted = max(0, int(res.rowcount or 0))
        except Exception:
            logger.exception("Could not prune activity logs.")

        usage = get_storage_usage_report()
        return {
            "blobs_deleted": deleted_blobs,
            "files_deleted": deleted_files,
            "rejected_posts_deleted": rejected_posts_deleted,
            "trend_history_deleted": trend_history_deleted,
            "activity_deleted": activity_deleted,
            "warnings": usage.get("warnings", []),
        }
    finally:
        _cleanup_lock.release()


# --------------------------------------------------
# STARTUP AND SHUTDOWN
# --------------------------------------------------

@app.on_event("startup")
def startup():
    init_db()
    try:
        cleanup_result = cleanup_expired_media()
        if cleanup_result["blobs_deleted"] or cleanup_result["files_deleted"]:
            logger.info("Expired media cleanup: %s", cleanup_result)
    except Exception:
        logger.exception("Expired media cleanup failed; startup will continue safely.")
    if SCHEDULER_ENABLED and not scheduler.running:
        scheduler.add_job(
            discover_and_store,
            "interval",
            minutes=TREND_DISCOVERY_INTERVAL_MINUTES,
            id="trend_discovery",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            next_run_time=now(),
        )

        scheduler.add_job(
            cleanup_expired_media,
            "interval",
            hours=1,
            id="expired_media_cleanup",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            next_run_time=now() + timedelta(hours=1),
        )

        scheduler.add_job(
            publish_due,
            "interval",
            seconds=45,
            id="publisher",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=300,
            next_run_time=now(),
        )

        scheduler.add_job(
            schedule_approved_pending,
            "interval",
            seconds=60,
            id="approved_post_scheduler",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=300,
            next_run_time=now(),
        )

        scheduler.add_job(
            keep_alive_ping,
            "interval",
            minutes=10,
            id="keep_alive_ping",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            next_run_time=now(),
        )

        scheduler.add_job(
            _recover_and_retry_reel_jobs,
            "interval",
            minutes=5,
            id="reel_worker_recovery",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=300,
        )

        scheduler.start()

    if SCHEDULER_ENABLED:
        log(
            "scheduler_started",
            f"Trend refresh, publishing, and Reel recovery jobs are active. Content generation starts on user request. "
            f"Keep-alive ping {'enabled' if HEALTH_PING_ENABLED else 'disabled'} "
            f"(PUBLIC_BASE_URL={os.getenv('PUBLIC_BASE_URL', 'not set')})."
        )
    else:
        log("scheduler_disabled", "Background jobs are disabled by SCHEDULER_ENABLED.")

    # Run publish_due() and Reel recovery immediately on startup to recover
    # jobs interrupted while the dyno was sleeping or restarting.
    if SCHEDULER_ENABLED:
        threading.Thread(target=publish_due, daemon=True, name="startup_publish_recovery").start()
        threading.Thread(target=_recover_and_retry_reel_jobs, daemon=True, name="startup_reel_recovery").start()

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


@app.get("/privacy-policy", response_class=HTMLResponse)
def privacy_policy():
    """Serve the public privacy policy without requiring an Instagram session."""
    page = STATIC / "privacy-policy.html"

    if not page.is_file():
        raise HTTPException(404, "Privacy policy page not found.")

    return page.read_text(encoding="utf-8")


def _owner_has_media(user_id, filename):
    with connect() as c:
        return c.execute(
            """
            SELECT 1 FROM posts
            WHERE owner_user_id=? AND (
                image_path=? OR image_path=? OR image_path=?
            )
            UNION ALL
            SELECT 1 FROM suggested_posts
            WHERE owner_user_id=? AND (
                image_path=? OR image_path=? OR image_path=?
            )
            LIMIT 1
            """,
            (
                user_id, filename, f"/media/{filename}", str(OUTPUTS / filename),
                user_id, filename, f"/media/{filename}", str(OUTPUTS / filename),
            ),
        ).fetchone() is not None


def signed_media_url(user_id, filename):
    from urllib.parse import quote

    base = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if not base.startswith("https://"):
        raise RuntimeError("PUBLIC_BASE_URL must be HTTPS to publish Instagram media.")
    expires = str(int(authentication.utc_now().timestamp() + authentication.MEDIA_SIGNATURE_TTL.total_seconds()))
    signature = authentication.media_signature(user_id, filename, expires)
    return (
        f"{base}/media/{quote(filename)}?owner={quote(str(user_id))}"
        f"&expires={expires}&signature={signature}&format=instagram"
    )


def instagram_media_url(user_id, filename):
    """Persist an Instagram-ready image and return a stable public URL for Meta."""
    from urllib.parse import quote

    if not media_storage.enabled():
        raise RuntimeError(
            "Instagram image publishing requires PostgreSQL-backed persistent media storage."
        )
    if Path(filename).name != filename or not filename:
        raise RuntimeError("Invalid generated image reference.")
    base = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if not base.startswith("https://"):
        raise RuntimeError("PUBLIC_BASE_URL must be HTTPS to publish Instagram media.")
    path = (OUTPUTS / filename).resolve()
    if path.parent != OUTPUTS.resolve():
        raise RuntimeError("Invalid generated image reference.")
    if not path.is_file():
        media_storage.ensure_local(path, OUTPUTS)
    if not path.is_file():
        raise RuntimeError("Generated image file is missing from persistent media storage.")
    try:
        media_storage.store_file(path, OUTPUTS, replace_existing=True)
        # Fail before contacting Meta if the source cannot be decoded or converted.
        instagram_image_bytes(path)
    except (HTTPException, OSError, ValueError) as exc:
        raise RuntimeError("Generated image is invalid or could not be stored persistently.") from exc
    signature = authentication.permanent_media_signature(user_id, filename)
    return (
        f"{base}/media/{quote(filename)}?owner={quote(str(user_id))}"
        f"&signature={signature}&format=instagram&permanent=1"
    )


def instagram_image_bytes(path):
    try:
        source_file = io.BytesIO(path) if isinstance(path, (bytes, bytearray)) else path
        with Image.open(source_file) as source:
            image = ImageOps.exif_transpose(source)
            if image.mode in ("RGBA", "LA") or "transparency" in image.info:
                rgba = image.convert("RGBA")
                background = Image.new("RGB", rgba.size, "white")
                background.paste(rgba, mask=rgba.getchannel("A"))
                image = background
            else:
                image = image.convert("RGB")
    except (OSError, UnidentifiedImageError, ValueError) as exc:
        raise HTTPException(422, "Instagram could not use this generated image.") from exc

    width, height = image.size
    ratio = width / height
    if ratio < 0.8:
        cropped_height = int(width / 0.8)
        top = (height - cropped_height) // 2
        image = image.crop((0, top, width, top + cropped_height))
    elif ratio > 1.91:
        cropped_width = int(height * 1.91)
        left = (width - cropped_width) // 2
        image = image.crop((left, 0, left + cropped_width, height))

    if min(image.size) < 320:
        raise HTTPException(422, "Instagram images must be at least 320 pixels wide and tall.")

    image.thumbnail((1440, 1440), Image.Resampling.LANCZOS)
    for quality in (90, 85, 80, 75, 70, 65, 60):
        output = io.BytesIO()
        image.save(output, format="JPEG", quality=quality, optimize=True)
        image_data = output.getvalue()
        if len(image_data) <= 8 * 1024 * 1024:
            return image_data
    raise HTTPException(413, "Instagram images must be 8 MB or smaller after JPEG conversion.")


@app.get("/media/{filename}")
def media(filename: str, request: Request, format: str = "original"):
    # Prevent path traversal.
    if Path(filename).name != filename:
        raise HTTPException(404)
    if format not in ("original", "instagram"):
        raise HTTPException(400, "Unsupported media format.")

    authorized = False
    owner = request.query_params.get("owner", "")
    signature = request.query_params.get("signature", "")
    permanent = request.query_params.get("permanent") == "1"
    if permanent:
        authorized = bool(
            media_storage.enabled()
            and owner
            and authentication.valid_permanent_media_signature(owner, filename, signature)
            and _owner_has_media(owner, filename)
        )
    else:
        try:
            user = require_user(request)
            authorized = _owner_has_media(user["user_id"], filename)
        except HTTPException:
            expires = request.query_params.get("expires", "")
            if owner and authentication.valid_media_signature(
                owner, filename, expires, signature
            ):
                authorized = _owner_has_media(owner, filename)
    if not authorized:
        raise HTTPException(404)

    path = (OUTPUTS / filename).resolve()

    if path.parent != OUTPUTS.resolve():
        raise HTTPException(404)
    if permanent:
        try:
            image_data = media_storage.read_file(path, OUTPUTS)
        except Exception as exc:
            logger.exception("Persistent Instagram media lookup failed")
            raise HTTPException(503, "Persistent media storage is temporarily unavailable.") from exc
        if image_data is None:
            raise HTTPException(404)
        return Response(
            content=instagram_image_bytes(image_data),
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    if not path.is_file():
        try:
            media_storage.ensure_local(path, OUTPUTS)
        except Exception as exc:
            logger.exception("PostgreSQL media restore failed")
            raise HTTPException(503, "Media storage is temporarily unavailable.") from exc
    if not path.is_file():
        raise HTTPException(404)

    if format == "instagram":
        return Response(
            content=instagram_image_bytes(path),
            media_type="image/jpeg",
            headers={"Cache-Control": "private, no-store"},
        )
    return FileResponse(path, headers={"Cache-Control": "private, no-store"})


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
    try:
        media_storage.store_file(path, OUTPUTS)
    except Exception as exc:
        path.unlink(missing_ok=True)
        logger.exception("PostgreSQL image persistence failed")
        raise HTTPException(503, "Media storage is temporarily unavailable.") from exc
    return {"ok": True, "image_url": f"/media/{filename}"}


# --------------------------------------------------
# AUTOMATED LOCAL REEL SUGGESTIONS
# --------------------------------------------------

REEL_AUTO_GENERATION = os.getenv("REEL_AUTO_GENERATION", "true").lower() in ("1", "true", "yes", "on")
REEL_OUTPUTS = OUTPUTS / "reels"
REEL_RENDERABLE_PROVIDERS = ("verified_free_ai_video", "local_flux_ffmpeg_motion")
_reel_job_lock = threading.Lock()
_reel_quota_lock = threading.Lock()
_reel_render_lock = threading.BoundedSemaphore(1)
_reel_jobs: set[tuple[str, str]] = set()
_reel_duration_cache_lock = threading.Lock()
_reel_duration_cache: dict[tuple[str, int, int], float] = {}


def _reel_folder(user_id: str, reel_id: int) -> Path:
    owner_key = hashlib.sha256(str(user_id).encode("utf-8")).hexdigest()[:20]
    return REEL_OUTPUTS / owner_key / str(int(reel_id))


def _cached_reel_duration(path: str | Path) -> float:
    video_path = Path(path).resolve()
    stat = video_path.stat()
    cache_key = (str(video_path), stat.st_mtime_ns, stat.st_size)
    with _reel_duration_cache_lock:
        cached = _reel_duration_cache.get(cache_key)
    if cached is not None:
        return cached
    duration = reel_tools.probe_video_duration(video_path)
    with _reel_duration_cache_lock:
        if len(_reel_duration_cache) >= 256:
            _reel_duration_cache.clear()
        _reel_duration_cache[cache_key] = duration
    return duration


def _reel_view(row: dict, user_id: str) -> dict:
    result = dict(row)
    expected_folder = _reel_folder(user_id, result.get("id")).resolve()
    result["hashtags"] = json.loads(result.get("hashtags") or "[]")
    result.pop("owner_user_id", None)
    renderable_video = result.get("provider") in REEL_RENDERABLE_PROVIDERS
    final_video_path = result.get("final_video_path")
    has_final = bool(final_video_path) and renderable_video
    has_source = bool(result.get("video_path")) and renderable_video
    if not renderable_video and result.get("status") == "ready_for_review":
        result["status"] = "failed"
        result["error"] = "This Reel video was not produced by a supported video pipeline and cannot be approved."
    has_voiceover = bool(result.get("voiceover_path"))
    has_subtitles = bool(result.get("subtitles_path"))
    for private_path in ("video_path", "voiceover_path", "subtitles_path", "final_video_path"):
        result.pop(private_path, None)
    thumbnail_path = result.pop("thumbnail_path", None)
    try:
        scenes = json.loads(result.get("scenes_json") or "[]")
        result["scenes"] = [
            {key: value for key, value in scene.items() if key != "image_path"}
            for scene in scenes if isinstance(scene, dict)
        ]
    except (ValueError, TypeError):
        result["scenes"] = []
    result.pop("scenes_json", None)
    duration = None
    final_path = Path(final_video_path).resolve() if has_final else None
    if final_path and final_path.parent == expected_folder and final_path.is_file():
        try:
            duration = _cached_reel_duration(final_path)
        except (OSError, RuntimeError, ValueError):
            pass
    result["duration"] = round(duration, 2) if duration is not None else None
    result["duration_label"] = f"{duration:.1f} s" if duration is not None else "Duration follows narration"
    result["resolution"] = "1080 × 1920 · 9:16" if has_final else "Not verified"
    result["provider"] = result.get("provider") or "Local motion graphics"
    result["video_url"] = (
        f"/api/reel-suggestions/{result['id']}/video?kind=final"
        if has_final else None
    )
    result["thumbnail_url"] = (
        f"/api/reel-suggestions/{result['id']}/video?kind=thumbnail"
        if has_final and thumbnail_path and Path(thumbnail_path).resolve().parent == expected_folder else None
    )
    result["source_video_url"] = (
        f"/api/reel-suggestions/{result['id']}/video?kind=source"
        if has_source else None
    )
    result["voiceover_url"] = (
        f"/api/reel-suggestions/{result['id']}/video?kind=voiceover"
        if has_voiceover else None
    )
    result["voiceover_status"] = "ready" if has_voiceover else "not generated"
    result["subtitle_status"] = "ready" if has_subtitles else "not generated"
    result["created_at"] = result.get("created_at") or ""
    return result


def _reel_ffmpeg_available() -> bool:
    try:
        reel_tools.ffmpeg_tools()
        return True
    except RuntimeError:
        return False


try:
    REEL_MAX_GENERATION_ATTEMPTS = max(1, int(os.getenv("REEL_MAX_GENERATION_ATTEMPTS", "4")))
except ValueError:
    REEL_MAX_GENERATION_ATTEMPTS = 4
REEL_STALE_AFTER = timedelta(minutes=30)


def recover_interrupted_reel_jobs():
    """Release durable image reservations and make abandoned work retryable."""
    for database_attempt in range(3):
        try:
            recovered = _recover_interrupted_reel_jobs_once()
            break
        except Exception as exc:
            if getattr(exc, "sqlstate", None) not in ("40P01", "40001") or database_attempt == 2:
                raise
            logger.warning(
                "reel_recovery_deadlock_retry attempt=%s max_attempts=3",
                database_attempt + 1,
            )
            time.sleep(0.1 * (database_attempt + 1))
    for reel_id, user_id in recovered:
        log("reel_worker_recovered", f"Reel #{reel_id} queued for automatic retry.", user_id)
    return len(recovered)


_REEL_RECOVERY_LOCK_ID = 781249031


def _recover_and_retry_reel_jobs() -> int:
    """Recover stale Reel jobs and start at most one due retry using saved assets."""
    try:
        recovered = recover_interrupted_reel_jobs()
    except Exception:
        logger.exception("reel_worker_recovery_failed")
        return 0
    if recovered:
        log("reel_recovery_summary", f"Recovered {recovered} interrupted Reel job(s).")

    available, message = _reel_generation_status()
    if not available:
        logger.debug("reel_retry_skipped_unavailable: %s", message)
        return recovered

    try:
        with connect() as c:
            retry_rows = [dict(row) for row in c.execute(
                "SELECT id,owner_user_id,topic,source_url,source_context "
                "FROM reel_suggestions "
                "WHERE status='failed' AND linked_post_id IS NULL "
                "AND next_retry_at IS NOT NULL AND next_retry_at<=? "
                "AND generation_attempts<? "
                "ORDER BY next_retry_at,id LIMIT 5",
                (now().isoformat(), REEL_MAX_GENERATION_ATTEMPTS),
            ).fetchall()]
    except Exception:
        logger.exception("reel_retry_query_failed")
        return recovered

    for row in retry_rows:
        started = _start_reel_worker(
            row["owner_user_id"],
            {
                "topic": row["topic"],
                "url": row.get("source_url") or "",
                "summary": row.get("source_context") or "",
            },
            int(row["id"]),
        )
        if started:
            logger.info("reel_auto_retry_started reel_id=%s owner_id=%s", row["id"], row["owner_user_id"])
            break
    return recovered


def _recover_interrupted_reel_jobs_once():
    stale_before = (now() - REEL_STALE_AFTER).isoformat()
    timestamp = now().isoformat()
    account = os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip() or "shared-cloudflare-account"
    recovered = []
    with connect() as c:
        if USE_POSTGRES:
            lock_row = c.execute(
                "SELECT pg_try_advisory_xact_lock(?) AS locked",
                (_REEL_RECOVERY_LOCK_ID,),
            ).fetchone()
            locked = lock_row["locked"] if isinstance(lock_row, dict) else lock_row[0]
            if not locked:
                logger.debug("reel_recovery_skipped_lock_held")
                return []
        stale = c.execute(
            "SELECT id,owner_user_id,updated_at,reservation_owner,reservation_date,"
            "reserved_images,generated_images FROM reel_suggestions "
            "WHERE status IN ('trend_discovered','processing') AND updated_at<?",
            (stale_before,),
        ).fetchall()
        for row in stale:
            reel = dict(row)
            reserved = max(0, int(reel.get("reserved_images") or 0))
            generated = max(0, int(reel.get("generated_images") or 0))
            # Pre-upgrade workers had no per-job marker. Their fixed reservation was four.
            if not reserved and not reel.get("reservation_date"):
                reserved = REEL_IMAGE_COUNT
            usage_owner = reel.get("reservation_owner") or account
            usage_date = reel.get("reservation_date") or str(reel.get("updated_at") or timestamp)[:10]
            c.execute(
                "UPDATE reel_image_generation_usage SET "
                "reserved_count=CASE WHEN reserved_count>=? THEN reserved_count-? ELSE 0 END, "
                "generated_count=generated_count+?,updated_at=? WHERE owner_user_id=? AND run_date=?",
                (reserved, reserved, generated, timestamp, usage_owner, usage_date),
            )
            c.execute(
                "UPDATE reel_suggestions SET status='failed',error=?,next_retry_at=?,updated_at=?,"
                "reservation_owner=NULL,reservation_date=NULL,reserved_images=0 "
                "WHERE id=? AND owner_user_id=? AND status IN ('trend_discovered','processing')",
                ("Reel worker stopped before completion; automatic retry queued.", timestamp,
                 timestamp, reel["id"], reel["owner_user_id"]),
            )
            recovered.append((reel["id"], reel["owner_user_id"]))
        # Reconcile counters from durable per-job markers; this also clears leaked
        # reservations written by versions predating those markers.
        usage_rows = c.execute(
            "SELECT owner_user_id,run_date FROM reel_image_generation_usage"
        ).fetchall()
        for usage in usage_rows:
            c.execute(
                "UPDATE reel_image_generation_usage SET reserved_count=("
                "SELECT COALESCE(SUM(reserved_images),0) FROM reel_suggestions "
                "WHERE reservation_owner=? AND reservation_date=?),updated_at=? "
                "WHERE owner_user_id=? AND run_date=? AND reserved_count!=("
                "SELECT COALESCE(SUM(reserved_images),0) FROM reel_suggestions "
                "WHERE reservation_owner=? AND reservation_date=?)",
                (usage["owner_user_id"], usage["run_date"], timestamp,
                 usage["owner_user_id"], usage["run_date"],
                 usage["owner_user_id"], usage["run_date"]),
            )
        # Queue failed generation records from older app versions, which had no
        # retry timestamp and would otherwise stay hidden from automatic recovery.
        c.execute(
            "UPDATE reel_suggestions SET next_retry_at=?,error=COALESCE(error,?) "
            "WHERE status='failed' AND next_retry_at IS NULL AND linked_post_id IS NULL "
            "AND generation_attempts<?",
            (timestamp, "Automatic generation retry queued after app recovery.",
             REEL_MAX_GENERATION_ATTEMPTS),
        )
    return recovered


def _reel_generation_status() -> tuple[bool, str]:
    provider = os.getenv("IMAGE_PROVIDER", "cloudflare").strip().lower()
    if provider not in ("cloudflare", "cloudflare-workers-ai", "flux-1-schnell"):
        return False, "Set IMAGE_PROVIDER=cloudflare to keep Reel images on the existing FLUX provider."
    if not cloudflare_image_status().get("configured"):
        return False, "Configure the existing Cloudflare Workers AI FLUX credentials to generate Reel images."
    if not _reel_ffmpeg_available():
        return False, "Install FFmpeg and FFprobe or configure FFMPEG_PATH to generate Reel videos."
    if not reel_tools.offline_voiceover_available():
        provider_mode = (os.getenv("REEL_TTS_PROVIDER") or "neural").strip().lower()
        if provider_mode not in ("offline", "sapi", "flite"):
            return False, "Install edge-tts>=7.0 for the configured neural Reel voice (or set REEL_TTS_PROVIDER=offline)."
        return False, "Install local Windows speech support or an FFmpeg build with the Flite voice filter."
    try:
        if shutil.disk_usage(OUTPUTS).free < 1024 * 1024 * 1024:
            return False, "At least 1 GB of local free storage is required before starting a Reel."
    except OSError:
        return False, "Local storage capacity could not be checked."
    return True, "Local Reel rendering is ready. It animates four FLUX images with FFmpeg and adds the configured neural voiceover, synchronized subtitles, and audio."


def _reel_provider_is_renderable(provider: str | None) -> bool:
    return provider in REEL_RENDERABLE_PROVIDERS


def _reel_record(reel_id: int, user_id: str):
    with connect() as c:
        row = c.execute(
            "SELECT * FROM reel_suggestions WHERE id=? AND owner_user_id=?",
            (reel_id, user_id),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Reel suggestion not found.")
    return dict(row)


REEL_COMPLETED_STATUSES = ("ready_for_review", "approved", "scheduled", "publishing", "published")
REEL_ACTIVE_STATUSES = ("trend_discovered", "processing", "awaiting_video")


def _reels_created_today(user_id: str) -> int:
    """Count completed Reels and live (non-stale) in-progress jobs created today.

    Failed, rejected, and stale abandoned processing rows do not permanently
    consume the daily target so retries and fresh generations stay unblocked.
    """
    current_time = now()
    current_day = current_time.date()
    today = current_day.isoformat()
    tomorrow = (current_day + timedelta(days=1)).isoformat()
    stale_before = (current_time - REEL_STALE_AFTER).isoformat()
    with connect() as c:
        row = c.execute(
            "SELECT COUNT(*) AS n FROM reel_suggestions "
            "WHERE owner_user_id=? AND created_at>=? AND created_at<? "
            "AND ("
            "  status IN ('ready_for_review','approved','scheduled','publishing','published') "
            "  OR (status IN ('trend_discovered','processing','awaiting_video') AND updated_at>=?)"
            ")",
            (user_id, today, tomorrow, stale_before),
        ).fetchone()
    return int(row["n"] or 0)


def _preserve_deleted_reel_daily_usage(c, user_id: str, created_at: str | None) -> None:
    today = now().date().isoformat()
    if str(created_at or "")[:10] != today:
        return
    key = f"reel_deleted_usage:{user_id}:{today}"
    c.execute(
        "INSERT INTO automation_state(key,value,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=CAST(COALESCE(automation_state.value,'0') AS INTEGER)+1,updated_at=excluded.updated_at",
        (key, "1", now().isoformat()),
    )


def _reel_topic_exists(user_id: str, topic: str) -> bool:
    key = topic_key(topic)
    with connect() as c:
        rows = c.execute(
            "SELECT topic_key,topic FROM reel_suggestions WHERE owner_user_id=?",
            (user_id,),
        ).fetchall()
    return any(
        row["topic_key"] == key or _topics_are_similar(topic, row["topic"])
        for row in rows
    )


def _generate_reel_artifacts(user_id: str, reel_id: int, topic: str, source_context: str = ""):
    available, message = _reel_generation_status()
    if not available:
        raise RuntimeError(message)
    folder = _reel_folder(user_id, reel_id)
    with connect() as c:
        existing = c.execute(
            "SELECT scenes_json,video_path,voiceover_path,narration,video_prompt,caption,hashtags FROM reel_suggestions "
            "WHERE id=? AND owner_user_id=?", (reel_id, user_id),
        ).fetchone()
    if existing:
        # Recover a worker that stopped after writing its source and narration.
        # Validate and finish the durable artifacts rather than calling FLUX or
        # rendering the same video again.
        source_path = Path(existing["video_path"] or folder / "source.mp4")
        voice_path = Path(existing["voiceover_path"] or folder / "voiceover.wav")
        if not source_path.is_file():
            media_storage.ensure_local(source_path, OUTPUTS)
        if not voice_path.is_file():
            media_storage.ensure_local(voice_path, OUTPUTS)
        if source_path.is_file() and voice_path.is_file() and existing["narration"]:
            try:
                reel_tools.validate_video(source_path)
            except (OSError, RuntimeError, ValueError):
                pass
            else:
                _process_reel_files(user_id, reel_id, voice_path=voice_path, source_validated=True)
                return
    # A failed Reel is an existing draft. Continue from its persisted copy so
    # recovery never replaces narration or scene choices with fresh AI output.
    stored_scenes = []
    if existing:
        try:
            stored_scenes = json.loads(existing["scenes_json"] or "[]")
        except (TypeError, ValueError):
            stored_scenes = []
    if (existing and str(existing["narration"] or "").strip()
            and reel_tools.MIN_REEL_SCENES <= len(stored_scenes) <= REEL_IMAGE_COUNT):
        try:
            stored_hashtags = json.loads(existing["hashtags"] or "[]")
        except (TypeError, ValueError):
            stored_hashtags = []
        assets = {
            "scenes": stored_scenes,
            "narration": existing["narration"],
            "video_prompt": existing["video_prompt"] or f"Existing scenes about: {topic}",
            "caption": existing["caption"] or topic,
            "hashtags": stored_hashtags,
        }
    else:
        assets = reel_tools.generate_reel_assets(topic, source_context)
    scenes = list(assets.get("scenes") or [])
    generated_images = 0
    if not reel_tools.MIN_REEL_SCENES <= len(scenes) <= REEL_IMAGE_COUNT:
        raise RuntimeError("A Reel needs three or four complete image scenes; generation will retry.")
    # A retry reuses each successfully persisted FLUX image. This keeps one
    # failed render from paying for images that were already generated.
    try:
        prior_scenes = json.loads(existing["scenes_json"] or "[]") if existing else []
    except (TypeError, ValueError):
        prior_scenes = []
    for index, scene in enumerate(scenes):
        if index < len(prior_scenes):
            prior_path = Path(prior_scenes[index].get("image_path") or "")
            if not prior_path.is_file() and str(prior_path):
                try:
                    media_storage.ensure_local(prior_path, OUTPUTS)
                except Exception:
                    pass
            if _post_image_is_valid(prior_path):
                scene["image_path"] = str(prior_path)
    missing_images = sum(not _post_image_is_valid(scene.get("image_path")) for scene in scenes)
    reel_date = now().astimezone(ZoneInfo("UTC")).date().isoformat()
    reel_usage_owner = os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip() or "shared-cloudflare-account"
    with connect() as c:
        if not USE_POSTGRES:
            c.execute("BEGIN IMMEDIATE")
        reel_row = c.execute(
            "SELECT reserved_images FROM reel_suggestions WHERE id=? AND owner_user_id=?",
            (reel_id, user_id),
        ).fetchone()
        if not reel_row:
            raise RuntimeError("Reel suggestion disappeared before generation started.")
        if int(reel_row["reserved_images"] or 0):
            raise RuntimeError("This Reel already has an active image reservation.")
        c.execute("""INSERT INTO reel_image_generation_usage(
            owner_user_id,run_date,generated_count,reserved_count,updated_at)
            VALUES(?,?,0,0,?) ON CONFLICT(owner_user_id,run_date) DO NOTHING""",
            (reel_usage_owner, reel_date, now().isoformat()))
        c.execute("UPDATE reel_image_generation_usage SET reserved_count=reserved_count+?,updated_at=? WHERE owner_user_id=? AND run_date=?",
                  (missing_images, now().isoformat(), reel_usage_owner, reel_date))
        c.execute("UPDATE reel_suggestions SET reservation_owner=?,reservation_date=?,reserved_images=?,generated_images=0 WHERE id=? AND owner_user_id=?",
                  (reel_usage_owner, reel_date, missing_images, reel_id, user_id))
    try:
        assets["hashtags"] = normalize_hashtags(assets.get("hashtags", []))
        with connect() as c:
            c.execute(
                """UPDATE reel_suggestions SET video_prompt=?,narration=?,caption=?,hashtags=?,scenes_json=?,
                   provider=?,status='processing',error=NULL,updated_at=? WHERE id=? AND owner_user_id=?""",
                (assets["video_prompt"], assets["narration"], assets["caption"],
                 json.dumps(assets["hashtags"]), json.dumps(scenes),
                 reel_tools.select_video_provider(), now().isoformat(), reel_id, user_id),
            )
        folder = _reel_folder(user_id, reel_id)
        folder.mkdir(parents=True, exist_ok=True)
        scene_signatures = set()
        with _reel_render_lock:
            for index, scene in enumerate(scenes):
                existing_image = Path(scene.get("image_path") or "")
                if existing_image.is_file() and existing_image.stat().st_size >= 128:
                    scene_signatures.add(hashlib.sha256(existing_image.read_bytes()).hexdigest())
                    continue
                prompt = str(scene.get("image_prompt") or scene.get("description") or topic)
                with connect() as c:
                    c.execute("UPDATE reel_suggestions SET updated_at=? WHERE id=? AND owner_user_id=? AND status='processing'",
                              (now().isoformat(), reel_id, user_id))
                image_path = None
                last_image_error = None
                for image_attempt in range(3):
                    try:
                        image_path = Path(create_reel_image(prompt, topic))
                        if not _post_image_is_valid(image_path):
                            raise RuntimeError("FLUX returned an invalid Reel image.")
                        signature = hashlib.sha256(image_path.read_bytes()).hexdigest()
                        if signature in scene_signatures:
                            raise RuntimeError("Cloudflare returned a duplicate Reel scene image.")
                        scene_signatures.add(signature)
                        break
                    except Exception as exc:
                        last_image_error = exc
                        logger.warning(
                            "reel_flux_image_failed reel_id=%s scene=%s attempt=%s provider_code=%s error=%s",
                            reel_id, index + 1, image_attempt + 1,
                            getattr(exc, "provider_code", None), str(exc)[:300],
                        )
                        if getattr(exc, "permanent", False) or image_attempt == 2:
                            raise
                        time.sleep(2 ** image_attempt)
                if image_path is None:
                    raise RuntimeError(f"FLUX could not generate scene {index + 1}: {last_image_error}")
                saved_image = folder / f"scene-{index + 1}{image_path.suffix or '.jpg'}"
                shutil.copy2(image_path, saved_image)
                media_storage.store_file(saved_image, OUTPUTS)
                scene["image_path"] = str(saved_image.resolve())
                generated_images += 1
                with connect() as c:
                    c.execute("UPDATE reel_suggestions SET scenes_json=?,generated_images=?,updated_at=? WHERE id=? AND owner_user_id=? AND status='processing'",
                              (json.dumps(scenes), generated_images, now().isoformat(), reel_id, user_id))
            ready_images = sum(_post_image_is_valid(scene.get("image_path")) for scene in scenes)
            if ready_images != len(scenes):
                raise RuntimeError(f"Only {ready_images} of {len(scenes)} required FLUX Reel images are valid. Generation will retry.")
            with connect() as c:
                c.execute("UPDATE reel_suggestions SET scenes_json=?,updated_at=? WHERE id=? AND owner_user_id=?",
                          (json.dumps(scenes), now().isoformat(), reel_id, user_id))
            voice = Path(existing["voiceover_path"] or folder / "voiceover.wav") if existing else folder / "voiceover.wav"
            if not voice.is_file() and str(voice):
                media_storage.ensure_local(voice, OUTPUTS)
            voice_is_valid = voice.is_file() and voice.stat().st_size >= 128
            if voice_is_valid:
                try:
                    voice_is_valid = reel_tools.wav_duration(voice) > 0
                except (OSError, RuntimeError, ValueError, wave.Error):
                    voice_is_valid = False
            if not voice_is_valid:
                with connect() as c:
                    c.execute("UPDATE reel_suggestions SET updated_at=? WHERE id=? AND owner_user_id=? AND status='processing'",
                              (now().isoformat(), reel_id, user_id))
                voice = reel_tools.generate_voiceover(assets["narration"], folder / "voiceover.wav")
            media_storage.store_file(voice, OUTPUTS)
            narration_duration = reel_tools.wav_duration(voice)
        source_path = folder / "source.mp4"
        if source_path.is_file():
            try:
                reel_tools.validate_video(source_path)
            except (OSError, RuntimeError, ValueError):
                source_path.unlink(missing_ok=True)
        if not source_path.is_file():
            with connect() as c:
                c.execute("UPDATE reel_suggestions SET updated_at=? WHERE id=? AND owner_user_id=? AND status='processing'",
                          (now().isoformat(), reel_id, user_id))
            source_path = reel_tools.create_motion_video(
                topic, scenes, source_path, duration=narration_duration,
            )
            media_storage.store_file(source_path, OUTPUTS)
            with connect() as c:
                c.execute("UPDATE reel_suggestions SET video_path=?,voiceover_path=?,updated_at=? WHERE id=? AND owner_user_id=? AND status='processing'",
                          (str(source_path), str(voice), now().isoformat(), reel_id, user_id))
            _process_reel_files(user_id, reel_id, voice_path=voice, source_validated=True)
    finally:
        with connect() as c:
            reservation = c.execute(
                "SELECT reservation_owner,reservation_date,reserved_images,generated_images "
                "FROM reel_suggestions WHERE id=? AND owner_user_id=?", (reel_id, user_id),
            ).fetchone()
            if reservation and reservation["reservation_owner"]:
                c.execute("""UPDATE reel_image_generation_usage
                    SET reserved_count=CASE WHEN reserved_count>=? THEN reserved_count-? ELSE 0 END,
                        generated_count=generated_count+?,updated_at=?
                    WHERE owner_user_id=? AND run_date=?""",
                    (reservation["reserved_images"], reservation["reserved_images"],
                     reservation["generated_images"], now().isoformat(),
                     reservation["reservation_owner"], reservation["reservation_date"]))
                c.execute("""UPDATE reel_suggestions SET reservation_owner=NULL,reservation_date=NULL,
                    reserved_images=0 WHERE id=? AND owner_user_id=?""", (reel_id, user_id))


def _create_reel_prompt(user_id: str, trend: dict):
    topic = str(trend.get("topic") or "").strip()
    if not topic:
        return
    key = topic_key(topic)
    if _reel_topic_exists(user_id, topic):
        return
    with connect() as c:
        inserted = c.execute(
            """INSERT INTO reel_suggestions(owner_user_id,topic_key,trend_id,topic,
               source_url,source_context,status,created_at,updated_at)
               VALUES(?,?,?,?,?,?,'trend_discovered',?,?)
               ON CONFLICT(owner_user_id,topic_key) DO NOTHING""",
            (user_id, key, trend.get("id"), topic, trend.get("url"), trend.get("summary") or "",
             now().isoformat(), now().isoformat()),
        )
        if inserted.rowcount != 1:
            return
        reel_row = c.execute(
            "SELECT id FROM reel_suggestions WHERE owner_user_id=? AND topic_key=?",
            (user_id, key),
        ).fetchone()
        reel_id = reel_row["id"]
    return reel_id


def _start_reel_worker(user_id: str, trend: dict, reel_id: int):
    if not trend.get("summary"):
        with connect() as c:
            context_row = c.execute(
                "SELECT source_context FROM reel_suggestions WHERE id=? AND owner_user_id=?",
                (reel_id, user_id),
            ).fetchone()
        if context_row:
            trend = {**trend, "summary": context_row["source_context"] or ""}
    job = (str(user_id), topic_key(trend.get("topic", "")))
    with _reel_job_lock:
        # Up to four sequential FLUX calls plus FFmpeg are safe on the supported 8 GB laptop.
        if job in _reel_jobs or _reel_jobs:
            return False
        _reel_jobs.add(job)

    claimed = None
    for database_attempt in range(3):
        try:
            with connect() as c:
                claimed = c.execute(
                    "UPDATE reel_suggestions SET status='processing',error=NULL,next_retry_at=NULL,"
                    "generation_attempts=generation_attempts+1,updated_at=? "
                    "WHERE id=? AND owner_user_id=? AND status IN ('trend_discovered','failed','rejected','awaiting_video') "
                    "AND generation_attempts<?",
                    (now().isoformat(), reel_id, user_id, REEL_MAX_GENERATION_ATTEMPTS),
                )
            break
        except Exception as exc:
            sqlstate = getattr(exc, "sqlstate", None)
            if sqlstate not in ("40P01", "40001") or database_attempt == 2:
                with _reel_job_lock:
                    _reel_jobs.discard(job)
                logger.exception("Reel worker database claim failed for Reel %s", reel_id)
                return False
            logger.warning(
                "reel_worker_claim_transaction_retry reel_id=%s attempt=%s sqlstate=%s",
                reel_id, database_attempt + 1, sqlstate,
            )
            time.sleep(0.1 * (database_attempt + 1))
    if claimed.rowcount != 1:
        with _reel_job_lock:
            _reel_jobs.discard(job)
        return False

    def worker():
        quota_exhausted = False
        try:
            _generate_reel_artifacts(user_id, reel_id, trend["topic"], trend.get("summary") or trend.get("source", ""))
            with connect() as c:
                status = c.execute("SELECT status FROM reel_suggestions WHERE id=? AND owner_user_id=?",
                                   (reel_id, user_id)).fetchone()
            if not status or status["status"] != "ready_for_review":
                raise RuntimeError("Reel rendering did not pass final MP4 validation.")
        except Exception as exc:
            permanent_provider_error = bool(getattr(exc, "permanent", False))
            quota_exhausted = bool(getattr(exc, "quota_exhausted", False))
            with connect() as c:
                row = c.execute("SELECT generation_attempts FROM reel_suggestions WHERE id=? AND owner_user_id=?",
                                (reel_id, user_id)).fetchone()
                attempts = int(row["generation_attempts"] or 1) if row else REEL_MAX_GENERATION_ATTEMPTS
                retry_at = None
                if quota_exhausted:
                    retry_at = (now() + timedelta(hours=24)).isoformat()
                    c.execute("UPDATE reel_suggestions SET status='failed',error=?,next_retry_at=?,generation_attempts=0,updated_at=? WHERE id=? AND owner_user_id=? AND status!='ready_for_review'",
                              (str(exc), retry_at, now().isoformat(), reel_id, user_id))
                elif attempts < REEL_MAX_GENERATION_ATTEMPTS and not permanent_provider_error:
                    delay = min(60 * (2 ** max(0, attempts - 1)), 15 * 60)
                    retry_at = (now() + timedelta(seconds=delay)).isoformat()
                if not quota_exhausted:
                    c.execute("UPDATE reel_suggestions SET status='failed',error=?,next_retry_at=?,updated_at=? WHERE id=? AND owner_user_id=? AND status!='ready_for_review'",
                              (str(exc), retry_at, now().isoformat(), reel_id, user_id))
            log("reel_generation_error", f"Reel #{reel_id}: {exc}", user_id)
            logger.exception("reel_generation_failed reel_id=%s owner_id=%s retry_at=%s", reel_id, user_id, retry_at)
        finally:
            with _reel_job_lock:
                _reel_jobs.discard(job)

    try:
        threading.Thread(target=worker, name=f"reel-generation-{reel_id}", daemon=True).start()
    except Exception as exc:
        with _reel_job_lock:
            _reel_jobs.discard(job)
        retry_at = (now() + timedelta(seconds=60)).isoformat()
        try:
            with connect() as c:
                c.execute(
                    "UPDATE reel_suggestions SET status='failed',error=?,next_retry_at=?,updated_at=? "
                    "WHERE id=? AND owner_user_id=? AND status='processing'",
                    (f"Reel worker could not start: {exc}", retry_at, now().isoformat(), reel_id, user_id),
                )
        except Exception:
            logger.exception("Could not persist failed Reel worker startup for Reel %s", reel_id)
        logger.exception("Reel worker thread failed to start for Reel %s", reel_id)
        return False
    return True


def generate_daily_reel_suggestions():
    """Create up to the configured daily Reel target for authenticated workspaces."""
    if not _reel_auto_enabled() or REEL_DAILY_TARGET <= 0:
        return

    available, message = _reel_generation_status()
    if not available:
        logger.info("Daily Reel generation skipped: %s", message)
        return

    # Only workspaces with a live authenticated Meta session and a usable
    # Instagram token are eligible. Suggestions remain workspace-shared.
    try:
        workspace_ids = authenticated_account_user_ids()
    except Exception:
        logger.exception("Could not determine authenticated workspaces for Reel generation")
        return
    if not workspace_ids:
        return

    try:
        discover_and_store()
    except Exception:
        # A failed refresh should not discard already-discovered, usable trends.
        logger.exception("Daily Reel trend refresh failed; using stored trends")

    try:
        with connect() as c:
            rows = c.execute(
                "SELECT * FROM trends ORDER BY discovered_at DESC,id DESC LIMIT 300"
            ).fetchall()
        # Convert sqlite3.Row / database rows before trend helpers use .get().
        trend_rows = [dict(row) for row in rows]
        eligible_trends = filter_software_it_topics(trend_rows)
        # Some clearly technology-labelled stories (for example satellite
        # launches carrying climate-monitoring instruments) are rejected by
        # the text-only filter despite having an explicit Technology category.
        # Preserve those category-confirmed rows only when the text filter
        # found no candidates; this keeps the normal strict filter in control
        # whenever it returns usable results.
        if not eligible_trends:
            technology_categories = {
                "technology", "tech", "software", "it",
                "information technology", "artificial intelligence",
                "cybersecurity", "cloud computing", "gadgets",
                "programming", "startups",
            }
            eligible_trends = [
                trend for trend in trend_rows
                if str(trend.get("category") or "").strip().lower()
                in technology_categories
            ]
        trends = diversify_topics(eligible_trends, limit=100)
        trends = [dict(trend) for trend in trends if isinstance(trend, dict)]
    except Exception:
        logger.exception("Could not prepare trends for daily Reel generation")
        return

    if not trends:
        logger.info("Daily Reel generation skipped: no eligible technology trends")
        return

    for workspace_id in workspace_ids:
        user_id = str(workspace_id or "").strip()
        if not user_id:
            continue

        try:
            created_today = _reels_created_today(user_id)
            remaining = max(0, REEL_DAILY_TARGET - created_today)
            if not remaining:
                continue

            created_topics = set()
            for trend in trends:
                if remaining <= 0:
                    break

                topic = str(trend.get("topic") or "").strip()
                if not topic:
                    continue
                key = topic_key(topic)
                if key in created_topics or _reel_topic_exists(user_id, topic):
                    continue

                source_url = str(trend.get("url") or "").strip()
                if source_url and not valid_article_url(source_url):
                    continue

                # Recheck the quota while holding the same lock used by the
                # manual-generation endpoint, preventing a scheduler/manual
                # race from exceeding three Reels per workspace per day.
                with _reel_quota_lock:
                    if _reels_created_today(user_id) >= REEL_DAILY_TARGET:
                        break
                    reel_id = _create_reel_prompt(user_id, trend)
                if not reel_id:
                    continue

                created_topics.add(key)
                remaining -= 1
                if not _start_reel_worker(user_id, trend, reel_id):
                    logger.warning(
                        "Daily Reel %s was saved but its worker did not start",
                        reel_id,
                    )
        except Exception:
            logger.exception("Daily Reel generation failed for workspace %s", user_id)



@app.get("/api/reel-suggestions")
def list_reel_suggestions(user=Depends(require_user)):
    current_owner = owner_id(user)
    with connect() as c:
        rows = c.execute(
            "SELECT * FROM reel_suggestions WHERE owner_user_id=? ORDER BY created_at DESC,id DESC",
            (current_owner,),
        ).fetchall()
    generation_available, generation_message = _reel_generation_status()
    return {"reels": [_reel_view(dict(row), current_owner) for row in rows],
            "daily_target": REEL_DAILY_TARGET, "daily_count": _reels_created_today(current_owner),
            "auto_generation": _reel_auto_enabled(),
            "video_provider": reel_tools.select_video_provider(),
            "video_generation_available": generation_available,
            "video_generation_message": generation_message,
            "hardware": reel_tools.hardware_report(REEL_OUTPUTS),
            "paid_video_generation": False, "ffmpeg_available": _reel_ffmpeg_available(),
            "batch": _reel_batch_snapshot(current_owner)}


@app.get("/api/reel-suggestions/batch-status")
def reel_generation_batch_status(user=Depends(require_user)):
    current_owner = owner_id(user)
    snapshot = _reel_batch_snapshot(current_owner)
    snapshot["daily_target"] = REEL_DAILY_TARGET
    snapshot["daily_count"] = _reels_created_today(current_owner)
    available, message = _reel_generation_status()
    snapshot["video_generation_available"] = available
    snapshot["video_generation_message"] = message
    return snapshot


@app.post("/api/reel-suggestions/recover-failed")
def recover_one_failed_reel(user=Depends(require_user)):
    """Owner-authorized recovery of one existing Reel using only saved content."""
    current_owner = owner_id(user)

    # Choose an existing failed generation for this owner. The selected record
    # is then claimed with a status-guarded update, so simultaneous requests
    # cannot start duplicate work for the same Reel.
    with connect() as c:
        candidate = c.execute(
            "SELECT id,topic,source_context,scenes_json,narration FROM reel_suggestions "
            "WHERE owner_user_id=? AND status='failed' AND linked_post_id IS NULL "
            "ORDER BY created_at,id LIMIT 1",
            (current_owner,),
        ).fetchone()
    if not candidate:
        raise HTTPException(404, "No unlinked Failed Reel is available for recovery.")
    candidate = dict(candidate)
    try:
        scenes = json.loads(candidate.get("scenes_json") or "[]")
    except (TypeError, ValueError):
        scenes = []
    if (not str(candidate.get("narration") or "").strip()
            or not reel_tools.MIN_REEL_SCENES <= len(scenes) <= REEL_IMAGE_COUNT):
        raise HTTPException(
            409,
            "This Failed Reel does not have complete saved narration and scenes; recovery was not started.",
        )

    # Restore each saved image from PostgreSQL media storage when needed and
    # refuse recovery if any of the original scene images is unavailable.
    for scene in scenes:
        if not isinstance(scene, dict) or not scene.get("image_path"):
            raise HTTPException(409, "A saved scene image is missing; recovery was not started.")
        image_path = Path(scene["image_path"])
        try:
            if not image_path.is_file():
                media_storage.ensure_local(image_path, OUTPUTS)
            if not _post_image_is_valid(image_path):
                raise ValueError("invalid image")
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(
                409,
                "A saved scene image could not be verified; recovery was not started.",
            ) from exc

    # Retrying the claim transaction with a fresh connection is safe because
    # the guarded update only transitions this existing failed row once.
    claimed = None
    for database_attempt in range(3):
        try:
            with connect() as c:
                claimed = c.execute(
                    "UPDATE reel_suggestions SET status='trend_discovered',error=NULL,"
                    "next_retry_at=NULL,generation_attempts=0,updated_at=? "
                    "WHERE id=? AND owner_user_id=? AND status='failed' "
                    "AND linked_post_id IS NULL RETURNING id",
                    (now().isoformat(), candidate["id"], current_owner),
                )
            break
        except Exception as exc:
            sqlstate = getattr(exc, "sqlstate", None)
            if sqlstate not in ("40P01", "40001") or database_attempt == 2:
                logger.exception("Owner-authorized Reel recovery claim failed")
                raise HTTPException(503, "Reel recovery could not safely claim the existing Reel.") from exc
            logger.warning(
                "owner_reel_recovery_claim_retry reel_id=%s attempt=%s sqlstate=%s",
                candidate["id"], database_attempt + 1, sqlstate,
            )
            time.sleep(0.1 * (database_attempt + 1))
    if not claimed or claimed.rowcount != 1:
        raise HTTPException(409, "The Failed Reel changed before recovery could claim it.")

    started = _start_reel_worker(
        current_owner,
        {"topic": candidate["topic"], "source": "Owner-authorized recovery",
         "summary": candidate.get("source_context") or ""},
        int(candidate["id"]),
    )
    if not started:
        with connect() as c:
            c.execute(
                "UPDATE reel_suggestions SET status='failed',error=?,next_retry_at=?,updated_at=? "
                "WHERE id=? AND owner_user_id=? AND status='trend_discovered'",
                ("Owner-authorized recovery could not start; automatic retry remains queued.",
                 (now() + timedelta(seconds=60)).isoformat(), now().isoformat(),
                 candidate["id"], current_owner),
            )
        raise HTTPException(503, "Recovery could not start; the existing Reel remains queued for automatic recovery.")

    return {"ok": True, "status": "processing", "message": "The existing Failed Reel is being recovered."}


@app.get("/api/reel-suggestions/{reel_id}/colab-job")
def get_colab_reel_job(reel_id: int, user=Depends(require_user)):
    reel = _reel_record(reel_id, owner_id(user))
    if reel["status"] not in ("awaiting_video", "failed"):
        raise HTTPException(409, "Only an unfinished Reel can be sent to the Colab notebook.")
    return {
        "job_id": reel_id,
        "topic": reel["topic"],
        "source_url": reel.get("source_url") or "",
        "created_at": reel["created_at"],
        "requirements": {"duration_seconds": "match complete narration", "width": 1080, "height": 1920, "format": "mp4"},
    }


@app.post("/api/reel-suggestions/{reel_id}/import-ai-video")
async def import_colab_reel_video(
    reel_id: int,
    file: UploadFile = File(...),
    caption: str = Form(...),
    hashtags: str = Form(...),
    video_prompt: str = Form(...),
    job_id: int = Form(...),
    user=Depends(require_user),
):
    current_owner = owner_id(user)
    reel = _reel_record(reel_id, current_owner)
    if job_id != reel_id:
        raise HTTPException(409, "The Colab result belongs to a different Reel job.")
    if reel["status"] not in ("awaiting_video", "failed"):
        raise HTTPException(409, "This Reel is not awaiting a generated video.")
    if Path(file.filename or "").suffix.casefold() != ".mp4":
        raise HTTPException(415, "Upload the generated MP4 file.")
    try:
        tags = normalize_hashtags(json.loads(hashtags))
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, "Hashtags must be a JSON array.") from exc
    if not caption.strip() or not tags or not video_prompt.strip():
        raise HTTPException(422, "The Colab result must include its generated prompt, caption, and hashtags.")
    folder = _reel_folder(current_owner, reel_id)
    folder.mkdir(parents=True, exist_ok=True)
    temporary = folder / "colab-upload.mp4"
    final = folder / "final.mp4"
    total = 0
    try:
        with temporary.open("wb") as target:
            while chunk := await file.read(1024 * 1024):
                total += len(chunk)
                if total > 300 * 1024 * 1024:
                    raise HTTPException(413, "The MP4 must be 300 MB or smaller.")
                target.write(chunk)
        reel_tools.validate_video(temporary)
    except Exception as exc:
        temporary.unlink(missing_ok=True)
        with connect() as c:
            c.execute("UPDATE reel_suggestions SET status='failed',error=?,updated_at=? WHERE id=? AND owner_user_id=?",
                      (str(exc)[:1000], now().isoformat(), reel_id, current_owner))
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(422, f"Video validation failed: {exc}") from exc
    temporary.replace(final)
    try:
        media_storage.store_file(final, OUTPUTS)
    except Exception as exc:
        final.unlink(missing_ok=True)
        logger.exception("Imported Reel persistence to PostgreSQL failed")
        raise HTTPException(503, "Media storage is temporarily unavailable.") from exc
    with connect() as c:
        updated = c.execute(
            """UPDATE reel_suggestions SET video_prompt=?,caption=?,hashtags=?,video_path=?,
               final_video_path=?,provider='verified_free_ai_video',status='ready_for_review',
               error=NULL,updated_at=? WHERE id=? AND owner_user_id=? AND status IN ('awaiting_video','failed')""",
            (video_prompt.strip(), caption.strip(), json.dumps(tags), str(final), str(final),
             now().isoformat(), reel_id, current_owner),
        )
    if updated.rowcount != 1:
        final.unlink(missing_ok=True)
        raise HTTPException(409, "Reel status changed while the video was uploading.")
    return {"ok": True, "status": "ready_for_review", "video": _reel_view(_reel_record(reel_id, current_owner), current_owner)}


def _reel_auto_enabled() -> bool:
    # Reel creation is a background service. The old dashboard pause toggle was
    # removed with manual generation controls; deployment config remains the switch.
    return REEL_AUTO_GENERATION


@app.post("/api/reel-suggestions/settings")
def update_reel_settings(payload: dict, user=Depends(require_user)):
    enabled = payload.get("auto_generation") is True
    with connect() as c:
        c.execute("""INSERT INTO automation_state(key,value,updated_at) VALUES('reel_auto_generation',?,?)
                     ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
                  ("true" if enabled else "false", now().isoformat()))
    return {"ok": True, "auto_generation": enabled}


def _run_reel_batch_worker(user_id: str, queue: list[dict], existing_before: int, target: int):
    key = str(user_id)
    items = [
        {
            "index": idx + 1,
            "reel_id": int(entry["id"]),
            "topic": str(entry["topic"]),
            "status": "queued",
            "attempts": 0,
            "error": None,
        }
        for idx, entry in enumerate(queue)
    ]
    completed = 0
    failed = 0
    batch_error = None
    started_at = now().isoformat()

    def _set_batch(**updates):
        with _manual_reel_batch_lock:
            current = _manual_reel_batches.setdefault(key, {
                "status": "running",
                "target": target,
                "existing_before": existing_before,
                "completed": 0,
                "failed": 0,
                "total": target,
                "started_at": started_at,
                "updated_at": started_at,
                "completed_at": None,
                "error": None,
                "items": [],
            })
            current.update(updates)
            current["updated_at"] = now().isoformat()

    try:
        _set_batch(status="running", error=None, completed_at=None, items=list(items))
        stop_batch = False
        for item, entry in zip(items, queue):
            if stop_batch:
                item["status"] = "failed"
                item["error"] = batch_error or "Batch stopped after permanent provider error."
                failed += 1
                _set_batch(completed=completed, failed=failed, error=batch_error, items=list(items))
                continue

            reel_id = int(entry["id"])
            topic = str(entry["topic"])
            source_context = str(entry.get("summary") or entry.get("source_context") or "")
            job = (key, topic_key(topic))
            with _reel_job_lock:
                if job in _reel_jobs:
                    item["status"] = "processing"
                    _set_batch(items=list(items))
                    continue
                _reel_jobs.add(job)

            reel_done = False
            last_exc = None
            try:
                for retry_index in range(2):
                    item["attempts"] = retry_index + 1
                    item["status"] = "processing"
                    item["error"] = None
                    _set_batch(completed=completed, failed=failed, items=list(items))
                    with connect() as c:
                        claimed = c.execute(
                            "UPDATE reel_suggestions SET status='processing',error=NULL,next_retry_at=NULL,"
                            "generation_attempts=generation_attempts+1,updated_at=? "
                            "WHERE id=? AND owner_user_id=? AND status IN ('trend_discovered','failed','rejected','awaiting_video') "
                            "AND generation_attempts<?",
                            (now().isoformat(), reel_id, user_id, REEL_MAX_GENERATION_ATTEMPTS),
                        )
                    if claimed.rowcount != 1:
                        with connect() as c:
                            existing_row = c.execute(
                                "SELECT status FROM reel_suggestions WHERE id=? AND owner_user_id=?",
                                (reel_id, user_id),
                            ).fetchone()
                        if existing_row and existing_row["status"] == "ready_for_review":
                            completed += 1
                            item["status"] = "ready_for_review"
                            reel_done = True
                        break
                    try:
                        _generate_reel_artifacts(user_id, reel_id, topic, source_context)
                        with connect() as c:
                            status_row = c.execute(
                                "SELECT status FROM reel_suggestions WHERE id=? AND owner_user_id=?",
                                (reel_id, user_id),
                            ).fetchone()
                        if not status_row or status_row["status"] != "ready_for_review":
                            raise RuntimeError("Reel rendering did not pass final MP4 validation.")
                        completed += 1
                        item["status"] = "ready_for_review"
                        item["error"] = None
                        reel_done = True
                        break
                    except Exception as exc:
                        last_exc = exc
                        permanent = _is_permanent_generation_error(exc)
                        quota_exhausted = bool(getattr(exc, "quota_exhausted", False))
                        retry_at = None
                        with connect() as c:
                            if quota_exhausted:
                                retry_at = (now() + timedelta(hours=24)).isoformat()
                                c.execute(
                                    "UPDATE reel_suggestions SET status='failed',error=?,next_retry_at=?,"
                                    "generation_attempts=0,updated_at=? WHERE id=? AND owner_user_id=? AND status!='ready_for_review'",
                                    (str(exc), retry_at, now().isoformat(), reel_id, user_id),
                                )
                            else:
                                if not permanent:
                                    retry_at = (now() + timedelta(seconds=60)).isoformat()
                                c.execute(
                                    "UPDATE reel_suggestions SET status='failed',error=?,next_retry_at=?,updated_at=? "
                                    "WHERE id=? AND owner_user_id=? AND status!='ready_for_review'",
                                    (str(exc), retry_at, now().isoformat(), reel_id, user_id),
                                )
                        log("reel_generation_error", f"Reel #{reel_id}: {exc}", user_id)
                        logger.exception("reel_batch_item_failed reel_id=%s owner_id=%s", reel_id, user_id)
                        if retry_index == 0 and _is_retryable_generation_error(exc):
                            time.sleep(2.0)
                            continue
                        if permanent:
                            batch_error = str(exc)[:500]
                            stop_batch = True
                        break
            finally:
                with _reel_job_lock:
                    _reel_jobs.discard(job)

            if not reel_done and item["status"] != "ready_for_review":
                failed += 1
                item["status"] = "failed"
                item["error"] = str(last_exc)[:400] if last_exc else "Reel generation could not complete."

            _set_batch(completed=completed, failed=failed, error=batch_error, items=list(items))

        total_ready = existing_before + completed
        if total_ready >= target or (len(queue) > 0 and failed == 0):
            final_status = "completed"
        elif completed > 0:
            final_status = "partial"
            if not batch_error:
                batch_error = f"Generated {completed} of {len(queue)} Reels. Retry to finish remaining Reels."
        else:
            final_status = "failed"
            if not batch_error:
                batch_error = "Could not generate Reels for this batch."

        _set_batch(
            status=final_status,
            completed=completed,
            failed=failed,
            error=batch_error,
            completed_at=now().isoformat(),
            items=list(items),
        )
        log("reel_batch_finished", f"status={final_status} completed={completed} failed={failed}", user_id)
    except Exception as exc:
        batch_error = str(exc)[:500]
        _set_batch(
            status="partial" if completed > 0 else "failed",
            completed=completed,
            failed=max(failed, 1 if completed == 0 else failed),
            error=batch_error,
            completed_at=now().isoformat(),
            items=list(items),
        )
        logger.exception("reel_batch_worker_error owner_id=%s", user_id)
    finally:
        with _manual_reel_batch_lock:
            _manual_reel_batch_active.discard(key)


@app.post("/api/reel-suggestions/generate")
def start_reel_suggestion(payload: dict, user=Depends(require_user)):
    current_owner = owner_id(user)
    available, message = _reel_generation_status()
    if not available:
        raise HTTPException(503, message)
    trend_id = payload.get("trend_id")
    custom_topic = str(payload.get("topic") or "").strip()

    # Preserve single-Reel workflow when a caller specifies a topic or trend_id.
    if trend_id or custom_topic:
        if _reels_created_today(current_owner) >= REEL_DAILY_TARGET:
            raise HTTPException(429, f"Daily Reel limit reached ({REEL_DAILY_TARGET}). Try again after the daily reset.")
        if trend_id:
            with connect() as c:
                trend = c.execute("SELECT * FROM trends WHERE id=?", (int(trend_id),)).fetchone()
            if not trend:
                raise HTTPException(404, "Trending topic not found.")
            selected = dict(trend)
        else:
            selected = {"topic": custom_topic, "source": "User-selected topic", "url": ""}
        if _reel_topic_exists(current_owner, selected["topic"]):
            raise HTTPException(409, "A Reel suggestion already exists for this or a very similar topic.")
        with _reel_quota_lock:
            if _reels_created_today(current_owner) >= REEL_DAILY_TARGET:
                raise HTTPException(429, f"Daily Reel limit reached ({REEL_DAILY_TARGET}). Try again after the daily reset.")
            reel_id = _create_reel_prompt(current_owner, selected)
            if not reel_id:
                raise HTTPException(409, "A Reel already exists for this topic.")
            if not _start_reel_worker(current_owner, selected, reel_id):
                with connect() as c:
                    c.execute("UPDATE reel_suggestions SET status='failed',error=?,updated_at=? WHERE id=? AND owner_user_id=?",
                              ("Two Reel jobs are already in progress. Retry when one finishes.", now().isoformat(), reel_id, current_owner))
                raise HTTPException(429, "Two Reel jobs are already in progress. Wait for one to finish.")
        return {"ok": True, "id": reel_id, "status": "trend_discovered", "topic": selected["topic"],
                "message": "Generating this topic's Reel with FLUX images, offline voiceover, subtitles, and FFmpeg."}

    # Default empty-payload request (header Generate Reels button):
    # Generate all remaining daily Reels (up to REEL_DAILY_TARGET = 3) in one batch.
    with _manual_reel_batch_lock:
        if current_owner in _manual_reel_batch_active:
            raise HTTPException(409, "Reel batch generation is already running for this account.")
        _manual_reel_batch_active.add(current_owner)

    try:
        current_day = now().date()
        today = current_day.isoformat()
        tomorrow = (current_day + timedelta(days=1)).isoformat()
        with connect() as c:
            existing_today_rows = c.execute(
                "SELECT id,topic,source_context,status FROM reel_suggestions "
                "WHERE owner_user_id=? AND created_at>=? AND created_at<? ORDER BY created_at,id",
                (current_owner, today, tomorrow),
            ).fetchall()
            trend_rows = [dict(row) for row in c.execute(
                "SELECT * FROM trends ORDER BY discovered_at DESC,id DESC LIMIT 300"
            ).fetchall()]

        # Reuse unfinished failed/queued Reels created today before creating new ones.
        retryable_today = [
            dict(row) for row in existing_today_rows
            if row["status"] in ("failed", "trend_discovered", "awaiting_video")
        ]
        ready_today = sum(
            1 for row in existing_today_rows
            if row["status"] in ("ready_for_review", "approved", "scheduled", "publishing", "published")
        )
        # Prioritize fresh trending topics before retrying unfinished Reels.
        retry_queue: list[dict] = []
        for row in retryable_today:
            retry_queue.append({
                "id": int(row["id"]),
                "topic": row["topic"],
                "summary": row.get("source_context") or "",
            })
        queue: list[dict] = []
        needed_new = max(0, REEL_DAILY_TARGET - _reels_created_today(current_owner))
        if needed_new > 0:
            eligible_trends = filter_software_it_topics(trend_rows)
            if not eligible_trends:
                eligible_trends = trend_rows
            diversified = diversify_topics(eligible_trends, limit=100)
            with _reel_quota_lock:
                for trend in diversified:
                    if needed_new <= 0:
                        break
                    topic = str(trend.get("topic") or "").strip()
                    if not topic or _reel_topic_exists(current_owner, topic):
                        continue
                    source_url = str(trend.get("url") or "").strip()
                    if source_url and not valid_article_url(source_url):
                        continue
                    if _reels_created_today(current_owner) >= REEL_DAILY_TARGET:
                        break
                    reel_id = _create_reel_prompt(current_owner, trend)
                    if not reel_id:
                        continue
                    queue.append({
                        "id": int(reel_id),
                        "topic": topic,
                        "summary": str(trend.get("summary") or ""),
                    })
                    needed_new -= 1
        # Retry unfinished Reels only when fresh trends do not fill the batch.
        remaining_slots = max(0, REEL_DAILY_TARGET - ready_today - len(queue))
        queue.extend(retry_queue[:remaining_slots])

        if not queue:
            with _manual_reel_batch_lock:
                _manual_reel_batch_active.discard(current_owner)
            if ready_today >= REEL_DAILY_TARGET or _reels_created_today(current_owner) >= REEL_DAILY_TARGET:
                raise HTTPException(429, f"Daily Reel limit reached ({REEL_DAILY_TARGET}). Try again after the daily reset.")
            raise HTTPException(409, "No new trending topics are available. Refresh trends and try again.")

        started_at = now().isoformat()
        with _manual_reel_batch_lock:
            _manual_reel_batches[current_owner] = {
                "status": "running",
                "target": REEL_DAILY_TARGET,
                "existing_before": ready_today,
                "completed": 0,
                "failed": 0,
                "total": REEL_DAILY_TARGET,
                "started_at": started_at,
                "updated_at": started_at,
                "completed_at": None,
                "error": None,
                "items": [
                    {
                        "index": idx + 1,
                        "reel_id": int(entry["id"]),
                        "topic": str(entry["topic"]),
                        "status": "queued",
                        "attempts": 0,
                        "error": None,
                    }
                    for idx, entry in enumerate(queue)
                ],
            }

        threading.Thread(
            target=_run_reel_batch_worker,
            args=(current_owner, queue, ready_today, REEL_DAILY_TARGET),
            name=f"reel-batch-{current_owner}",
            daemon=True,
        ).start()
    except HTTPException:
        with _manual_reel_batch_lock:
            _manual_reel_batch_active.discard(current_owner)
        raise
    except Exception as exc:
        with _manual_reel_batch_lock:
            _manual_reel_batch_active.discard(current_owner)
            _manual_reel_batches.pop(current_owner, None)
        raise HTTPException(503, f"Reel batch generation could not start: {exc}") from exc

    return {
        "ok": True,
        "started": True,
        "id": queue[0]["id"],
        "ids": [item["id"] for item in queue],
        "count": len(queue),
        "target": REEL_DAILY_TARGET,
        "status": "processing",
        "message": f"Generating {len(queue)} Reel{'s' if len(queue) != 1 else ''} (4 images + MP4 each) in a batch.",
        "batch": _reel_batch_snapshot(current_owner),
    }


@app.post("/api/reel-suggestions/{reel_id}/regenerate")
def regenerate_reel(reel_id: int, user=Depends(require_user)):
    current_owner = owner_id(user)
    reel = _reel_record(reel_id, current_owner)
    if reel["status"] not in ("failed", "rejected", "awaiting_video"):
        raise HTTPException(409, "Only an unfinished, failed, or rejected Reel can be regenerated.")
    with connect() as c:
        claimed = c.execute("UPDATE reel_suggestions SET status='trend_discovered',error=NULL,next_retry_at=NULL,generation_attempts=0,updated_at=? WHERE id=? AND owner_user_id=? AND status IN ('failed','rejected','awaiting_video')",
                            (now().isoformat(), reel_id, current_owner))
    if claimed.rowcount != 1:
        raise HTTPException(409, "Reel status changed before regeneration.")
    if not _start_reel_worker(current_owner, {"topic": reel["topic"], "source": "Regenerated Reel"}, reel_id):
        with connect() as c:
            c.execute("UPDATE reel_suggestions SET status='failed',error=?,updated_at=? WHERE id=? AND owner_user_id=?",
                      ("Two Reel jobs are already in progress. Retry generation later.", now().isoformat(), reel_id, current_owner))
        raise HTTPException(429, "Two Reel jobs are already in progress. Wait for one to finish.")
    return {"ok": True, "status": "trend_discovered"}


@app.patch("/api/reel-suggestions/{reel_id}")
def edit_reel_suggestion(reel_id: int, payload: dict, user=Depends(require_user)):
    current_owner = owner_id(user)
    reel = _reel_record(reel_id, current_owner)
    if reel["status"] != "ready_for_review":
        raise HTTPException(409, "Reel content can be edited after video processing is complete.")
    updates, values = [], []
    if "caption" in payload:
        caption = deduplicate_caption_hashtags(str(payload["caption"] or "").strip())
        if not caption:
            raise HTTPException(422, "Caption cannot be empty.")
        updates.append("caption=?")
        values.append(caption)
    if "hashtags" in payload:
        if not isinstance(payload["hashtags"], list):
            raise HTTPException(422, "Hashtags must be a list.")
        tags = normalize_hashtags(payload["hashtags"])
        if not tags:
            raise HTTPException(422, "Add at least one hashtag.")
        updates.append("hashtags=?")
        values.append(json.dumps(tags))
    if not updates:
        raise HTTPException(422, "No caption or hashtag changes were provided.")
    updates.append("updated_at=?")
    values.extend((now().isoformat(), reel_id, current_owner))
    with connect() as c:
        c.execute(f"UPDATE reel_suggestions SET {','.join(updates)} WHERE id=? AND owner_user_id=?", values)
    return {"ok": True}


@app.post("/api/reel-suggestions/{reel_id}/approve")
def approve_reel_suggestion(reel_id: int, user=Depends(require_user)):
    current_owner = owner_id(user)
    reel = _reel_record(reel_id, current_owner)
    if not _reel_provider_is_renderable(reel.get("provider")):
        raise HTTPException(409, "This Reel was not produced by a verified free AI video provider and cannot be scheduled.")
    if reel["status"] != "ready_for_review" or not reel.get("final_video_path"):
        raise HTTPException(409, "Preview and finish processing the Reel before approving it.")
    if not Path(reel["final_video_path"]).is_file():
        raise HTTPException(409, "The generated Reel video is missing.")
    slots = next_schedule_slots(1, current_owner, post=reel)
    if not slots:
        raise HTTPException(503, "No available schedule slot was found. Try again later.")
    selected = slots[0]
    with connect() as c:
        claimed = c.execute(
            "UPDATE reel_suggestions SET status='scheduled',scheduled_at=?,updated_at=? "
            "WHERE id=? AND owner_user_id=? AND status='ready_for_review' AND linked_post_id IS NULL",
            (selected.isoformat(), now().isoformat(), reel_id, current_owner),
        )
        if claimed.rowcount != 1:
            raise HTTPException(409, "Reel status changed or it was already scheduled.")
        inserted = c.execute(
            """INSERT INTO posts(topic,caption,hashtags,image_path,scheduled_at,status,created_at,
               owner_user_id,post_type,reel_id,approved_at) VALUES(?,?,?,?,?,'scheduled',?,?,'reel',?,?)
               RETURNING id""",
            (reel["topic"], reel["caption"], reel["hashtags"], reel["final_video_path"],
             selected.isoformat(), now().isoformat(), current_owner, reel_id, now().isoformat()),
        )
        post_id = inserted.fetchone()["id"]
        c.execute("UPDATE reel_suggestions SET linked_post_id=? WHERE id=? AND owner_user_id=?",
                  (post_id, reel_id, current_owner))
    return {"ok": True, "status": "scheduled", "scheduled_at": selected.isoformat(), "post_id": post_id}


@app.post("/api/reel-suggestions/{reel_id}/reject")
def reject_reel_suggestion(reel_id: int, user=Depends(require_user)):
    current_owner = owner_id(user)
    reel = _reel_record(reel_id, current_owner)
    if reel["status"] in ("publishing", "published"):
        raise HTTPException(409, "A Reel already publishing or published cannot be rejected here.")
    with connect() as c:
        c.execute("UPDATE reel_suggestions SET status='rejected',scheduled_at=NULL,linked_post_id=NULL,updated_at=? WHERE id=? AND owner_user_id=?",
                  (now().isoformat(), reel_id, current_owner))
        if reel.get("linked_post_id"):
            c.execute("UPDATE posts SET status='rejected',scheduled_at=NULL WHERE id=? AND owner_user_id=? AND status IN ('approved','scheduled','failed')",
                      (reel["linked_post_id"], current_owner))
    return {"ok": True, "status": "rejected"}


@app.delete("/api/reel-suggestions/failed")
def delete_failed_reel_suggestions(user=Depends(require_user)):
    current_owner = owner_id(user)
    with connect() as c:
        rows = c.execute(
            "SELECT id,created_at FROM reel_suggestions WHERE owner_user_id=? AND status='failed' AND linked_post_id IS NULL FOR UPDATE",
            (current_owner,),
        ).fetchall()
        deleted_ids = [int(row["id"]) for row in rows]
        try:
            media_storage.delete_trees(
                (_reel_folder(current_owner, reel_id) for reel_id in deleted_ids), OUTPUTS
            )
        except Exception as exc:
            logger.exception("PostgreSQL failed Reel media deletion failed")
            raise HTTPException(503, "Media storage is temporarily unavailable.") from exc
        for row in rows:
            reel_id = int(row["id"])
            c.execute(
                "DELETE FROM reel_suggestions WHERE id=? AND owner_user_id=? AND status='failed' AND linked_post_id IS NULL",
                (reel_id, current_owner),
            )
            _preserve_deleted_reel_daily_usage(c, current_owner, row["created_at"])
    import shutil as _shutil
    for reel_id in deleted_ids:
        folder = _reel_folder(current_owner, reel_id)
        if folder.exists() and folder.parent.parent.resolve() == REEL_OUTPUTS.resolve():
            _shutil.rmtree(folder)
    return {"ok": True, "deleted": len(deleted_ids)}


@app.delete("/api/reel-suggestions/{reel_id}")
def delete_reel_suggestion(reel_id: int, user=Depends(require_user)):
    current_owner = owner_id(user)
    folder = _reel_folder(current_owner, reel_id)
    with connect() as c:
        reel = c.execute(
            "SELECT status,linked_post_id,created_at FROM reel_suggestions WHERE id=? AND owner_user_id=? FOR UPDATE",
            (reel_id, current_owner),
        ).fetchone()
        if not reel:
            raise HTTPException(404, "Reel suggestion not found.")
        if reel["status"] != "failed" or reel["linked_post_id"]:
            raise HTTPException(409, "Only failed Reels without a linked post can be deleted.")
        try:
            media_storage.delete_tree(folder, OUTPUTS)
        except Exception as exc:
            logger.exception("PostgreSQL Reel media deletion failed")
            raise HTTPException(503, "Media storage is temporarily unavailable.") from exc
        deleted = c.execute("DELETE FROM reel_suggestions WHERE id=? AND owner_user_id=? AND status='failed' AND linked_post_id IS NULL",
                            (reel_id, current_owner)).rowcount
        if deleted:
            _preserve_deleted_reel_daily_usage(c, current_owner, reel["created_at"])
    if not deleted:
        raise HTTPException(409, "Only failed Reels without a linked post can be deleted.")
    import shutil as _shutil
    if folder.exists() and folder.parent.parent.resolve() == REEL_OUTPUTS.resolve():
        _shutil.rmtree(folder)
    return {"ok": True}


def _process_reel_files(user_id: str, reel_id: int, voice_path: str | Path | None = None,
                        source_validated: bool = False):
    reel = _reel_record(reel_id, user_id)
    source_path = Path(reel["video_path"] or "")
    folder = _reel_folder(user_id, reel_id)
    try:
        if not source_path.is_file():
            media_storage.ensure_local(source_path, OUTPUTS)
        if not source_validated:
            reel_tools.validate_video(source_path)
        voice = Path(voice_path) if voice_path else reel_tools.generate_voiceover(reel["narration"], folder / "voiceover.wav")
        narration_duration = reel_tools.wav_duration(voice)
        subtitles = reel_tools.write_subtitles(
            reel["narration"],
            folder / "subtitles.srt",
            duration=narration_duration,
            timings_path=voice.with_suffix(".timings.json"),
        )
        final = Path(reel.get("final_video_path") or folder / "final.mp4")
        if not final.is_file():
            media_storage.ensure_local(final, OUTPUTS)
        try:
            if not final.is_file():
                raise ValueError("Existing final Reel file is missing.")
            reel_tools.validate_video(final, require_audio=True)
        except (OSError, RuntimeError, ValueError):
            with connect() as c:
                c.execute("UPDATE reel_suggestions SET updated_at=? WHERE id=? AND owner_user_id=? AND status='processing'",
                          (now().isoformat(), reel_id, user_id))
            final = reel_tools.process_video(source_path, voice, subtitles, folder / "final.mp4")
            reel_tools.validate_video(final, require_audio=True)
            if os.getenv("REEL_COMPRESS_SECOND_PASS", "0").strip().lower() in ("1", "true", "yes", "on"):
                final = reel_tools.compress_video(final)
                reel_tools.validate_video(final, require_audio=True)
        thumbnail = folder / "thumbnail.jpg"
        if not thumbnail.is_file() or thumbnail.stat().st_size < 128:
            thumbnail = reel_tools.create_thumbnail(final, thumbnail)
        with connect() as c:
            c.execute("UPDATE reel_suggestions SET updated_at=? WHERE id=? AND owner_user_id=? AND status='processing'",
                      (now().isoformat(), reel_id, user_id))
        _, storage_errors = media_storage.sync_tree(folder, OUTPUTS, replace_existing=True)
        if storage_errors:
            raise RuntimeError(f"Could not persist {len(storage_errors)} Reel media file(s) to PostgreSQL.")
        if media_storage.enabled():
            stored_final = media_storage.read_file(final, OUTPUTS)
            if not stored_final or hashlib.sha256(stored_final).digest() != hashlib.sha256(final.read_bytes()).digest():
                raise RuntimeError("The validated final MP4 could not be verified in PostgreSQL media storage.")
            stored_thumb = media_storage.read_file(thumbnail, OUTPUTS)
            if not stored_thumb or len(stored_thumb) < 128:
                raise RuntimeError("The Reel thumbnail could not be verified in PostgreSQL media storage.")
        with connect() as c:
            updated = c.execute(
                """UPDATE reel_suggestions SET voiceover_path=?,subtitles_path=?,final_video_path=?,thumbnail_path=?,
                   status='ready_for_review',error=NULL,next_retry_at=NULL,updated_at=? WHERE id=? AND owner_user_id=?
                   AND status='processing'""",
                (str(voice), str(subtitles), str(final), str(thumbnail), now().isoformat(), reel_id, user_id),
            )
        if updated.rowcount != 1:
            raise RuntimeError("Reel status changed before the verified MP4 could be marked ready for approval.")
        _remove_ephemeral_reel_files(folder)
        log("reel_processed", f"Reel #{reel_id} is ready for human review.", user_id)
    except Exception as exc:
        retry_at = (now() + timedelta(seconds=120)).isoformat()
        with connect() as c:
            c.execute(
                "UPDATE reel_suggestions SET status='failed',error=?,next_retry_at=?,updated_at=? "
                "WHERE id=? AND owner_user_id=? AND status='processing'",
                (str(exc), retry_at, now().isoformat(), reel_id, user_id),
            )
        log("reel_processing_error", f"Reel #{reel_id}: {exc}", user_id)
        raise


@app.post("/api/reel-suggestions/{reel_id}/retry-processing")
def retry_reel_processing(reel_id: int, user=Depends(require_user)):
    current_owner = owner_id(user)
    reel = _reel_record(reel_id, current_owner)
    if reel["status"] != "failed" or not reel.get("video_path"):
        raise HTTPException(409, "Only a failed imported video can be processed again.")
    with connect() as c:
        c.execute("UPDATE reel_suggestions SET status='processing',error=NULL,updated_at=? WHERE id=? AND owner_user_id=?",
                  (now().isoformat(), reel_id, current_owner))
    threading.Thread(target=_process_reel_files, args=(current_owner, reel_id), daemon=True).start()
    return {"ok": True, "status": "processing"}


@app.post("/api/reel-suggestions/{reel_id}/regenerate-voiceover")
def regenerate_reel_voiceover(reel_id: int, user=Depends(require_user)):
    current_owner = owner_id(user)
    reel = _reel_record(reel_id, current_owner)
    if reel["status"] != "ready_for_review" or not reel.get("video_path"):
        raise HTTPException(409, "Voiceover can be regenerated after video import.")
    with connect() as c:
        c.execute("UPDATE reel_suggestions SET status='processing',error=NULL,updated_at=? WHERE id=? AND owner_user_id=?",
                  (now().isoformat(), reel_id, current_owner))
    def worker():
        try:
            folder = _reel_folder(current_owner, reel_id)
            source = Path(reel["video_path"])
            if not source.is_file():
                media_storage.ensure_local(source, OUTPUTS)
            voice = reel_tools.generate_voiceover(reel["narration"], folder / "voiceover.wav")
            subtitles = reel_tools.write_subtitles(
                reel["narration"],
                folder / "subtitles.srt",
                duration=reel_tools.wav_duration(voice),
                timings_path=voice.with_suffix(".timings.json"),
            )
            final = reel_tools.process_video(source, voice, subtitles, folder / "final.mp4")
            if os.getenv("REEL_COMPRESS_SECOND_PASS", "0").strip().lower() in ("1", "true", "yes", "on"):
                final = reel_tools.compress_video(final)
            _, storage_errors = media_storage.sync_tree(folder, OUTPUTS, replace_existing=True)
            if storage_errors:
                raise RuntimeError(f"Could not persist {len(storage_errors)} Reel media file(s) to PostgreSQL.")
            with connect() as c:
                c.execute("UPDATE reel_suggestions SET voiceover_path=?,subtitles_path=?,final_video_path=?,status='ready_for_review',error=NULL,updated_at=? WHERE id=? AND owner_user_id=?",
                          (str(voice), str(subtitles), str(final), now().isoformat(), reel_id, current_owner))
            _remove_ephemeral_reel_files(folder)
        except Exception as exc:
            with connect() as c:
                c.execute("UPDATE reel_suggestions SET status='failed',error=?,updated_at=? WHERE id=? AND owner_user_id=?",
                          (str(exc)[:1000], now().isoformat(), reel_id, current_owner))
    threading.Thread(target=worker, daemon=True).start()
    return {"ok": True, "status": "processing"}


@app.post("/api/reel-suggestions/{reel_id}/regenerate-subtitles")
def regenerate_reel_subtitles(reel_id: int, user=Depends(require_user)):
    return regenerate_reel_voiceover(reel_id, user)


@app.post("/api/reel-suggestions/{reel_id}/schedule")
def schedule_reel_suggestion(reel_id: int, payload: dict, user=Depends(require_user)):
    current_owner = owner_id(user)
    reel = _reel_record(reel_id, current_owner)
    if not _reel_provider_is_renderable(reel.get("provider")):
        raise HTTPException(409, "This Reel was not produced by a verified free AI video provider and cannot be scheduled.")
    if reel["status"] != "approved":
        raise HTTPException(409, "Explicitly approve this Reel before scheduling it.")
    if reel.get("linked_post_id"):
        raise HTTPException(409, "This Reel is already scheduled.")
    final_path = Path(reel.get("final_video_path") or "")
    if final_path and not final_path.is_file():
        media_storage.ensure_local(final_path, OUTPUTS)
    if not reel.get("final_video_path") or not final_path.is_file():
        raise HTTPException(409, "The processed Reel video is missing.")
    try:
        selected = datetime.fromisoformat(str(payload.get("scheduled_at") or ""))
    except ValueError as exc:
        raise HTTPException(422, "scheduled_at must be a valid ISO date and time.") from exc
    selected = selected.replace(tzinfo=TZ) if selected.tzinfo is None else selected.astimezone(TZ)
    if selected <= now() + timedelta(minutes=5):
        raise HTTPException(422, "Choose a future date and time.")
    with connect() as c:
        overlap = c.execute("SELECT id FROM posts WHERE owner_user_id=? AND scheduled_at=? AND status IN ('approved','scheduled','publishing') LIMIT 1",
                            (current_owner, selected.isoformat())).fetchone()
        if overlap:
            raise HTTPException(409, "This posting time is already in use.")
        claimed = c.execute(
            "UPDATE reel_suggestions SET status='scheduled',scheduled_at=?,updated_at=? WHERE id=? AND owner_user_id=? AND status='approved' AND linked_post_id IS NULL",
            (selected.isoformat(), now().isoformat(), reel_id, current_owner),
        )
        if claimed.rowcount != 1:
            raise HTTPException(409, "Reel status changed or it was already scheduled.")
        inserted = c.execute(
            """INSERT INTO posts(topic,caption,hashtags,image_path,scheduled_at,status,created_at,
               owner_user_id,post_type,reel_id,approved_at,explicitly_scheduled,target_account_id)
               VALUES(?,?,?,?,?,'scheduled',?,?,'reel',?,?,1,?)
               RETURNING id""",
            (reel["topic"], reel["caption"], reel["hashtags"], reel["final_video_path"],
             selected.isoformat(), now().isoformat(), current_owner, reel_id, now().isoformat(),
             active_account_id(user)),
        )
        post_id = inserted.fetchone()["id"]
        c.execute("UPDATE reel_suggestions SET linked_post_id=? WHERE id=? AND owner_user_id=?",
                  (post_id, reel_id, current_owner))
    return {"ok": True, "status": "scheduled", "scheduled_at": selected.isoformat(), "post_id": post_id}


@app.post("/api/reel-suggestions/{reel_id}/publish-now")
def publish_reel_now(reel_id: int, user=Depends(require_user)):
    current_owner = owner_id(user)
    reel = _reel_record(reel_id, current_owner)
    if reel["status"] not in ("scheduled", "failed") or not reel.get("linked_post_id"):
        raise HTTPException(409, "Only an approved, scheduled Reel can be published now.")
    with connect() as c:
        post = c.execute("SELECT status,instagram_id FROM posts WHERE id=? AND owner_user_id=? AND reel_id=?",
                         (reel["linked_post_id"], current_owner, reel_id)).fetchone()
    eligible_statuses = ("scheduled", "approved") if reel["status"] == "scheduled" else ("failed",)
    if not post or post["status"] not in eligible_statuses or post["instagram_id"]:
        raise HTTPException(409, "The linked Reel is no longer eligible for immediate publishing.")
    result = publish_now_immediately(int(reel["linked_post_id"]), user)
    return {"ok": True, "status": result.get("status"), "message": result.get("message")}


@app.get("/api/reel-suggestions/{reel_id}/video")
def get_reel_video(reel_id: int, kind: str = "final", user=Depends(require_user)):
    current_owner = owner_id(user)
    reel = _reel_record(reel_id, current_owner)
    column = {"final": "final_video_path", "source": "video_path", "voiceover": "voiceover_path",
              "thumbnail": "thumbnail_path"}.get(kind)
    if not column:
        raise HTTPException(422, "Unknown Reel media type.")
    path_value = reel.get(column)
    path = Path(path_value or "").resolve() if path_value else None
    expected_parent = _reel_folder(current_owner, reel_id).resolve()
    if path and path.parent == expected_parent and not path.is_file():
        try:
            media_storage.ensure_local(path, OUTPUTS)
        except Exception as exc:
            logger.exception("PostgreSQL Reel media restore failed")
            raise HTTPException(503, "Media storage is temporarily unavailable.") from exc
    if not path or path.parent != expected_parent or not path.is_file():
        raise HTTPException(404, "Reel media is not available.")
    media_type = "audio/wav" if kind == "voiceover" else "image/jpeg" if kind == "thumbnail" else "video/mp4"
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "private, no-store"})


@app.api_route("/reel-media/{reel_id}", methods=["GET", "HEAD"])
def public_reel_media(reel_id: int, owner: str, expires: str, signature: str):
    filename = f"reel-{int(reel_id)}-final.mp4"
    if not authentication.valid_media_signature(owner, filename, expires, signature):
        raise HTTPException(404)
    with connect() as c:
        row = c.execute("SELECT final_video_path FROM reel_suggestions WHERE id=? AND owner_user_id=? AND status IN ('scheduled','publishing','published')",
                        (reel_id, owner)).fetchone()
    if not row or not row["final_video_path"]:
        raise HTTPException(404)
    path = Path(row["final_video_path"]).resolve()
    if path.parent == _reel_folder(owner, reel_id).resolve() and not path.is_file():
        try:
            media_storage.ensure_local(path, OUTPUTS)
        except Exception as exc:
            logger.exception("PostgreSQL Reel media restore failed")
            raise HTTPException(503, "Media storage is temporarily unavailable.") from exc
    if path.parent != _reel_folder(owner, reel_id).resolve() or not path.is_file():
        raise HTTPException(404)
    return FileResponse(
        path,
        media_type="video/mp4",
        headers={
            "Cache-Control": "public, max-age=300",
            "Accept-Ranges": "bytes",
        },
    )


def signed_reel_url(user_id: str, reel_id: int) -> str:
    base = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if not base.startswith("https://"):
        raise RuntimeError("PUBLIC_BASE_URL must be HTTPS to publish Instagram Reels.")
    filename = f"reel-{int(reel_id)}-final.mp4"
    expires = str(int(authentication.utc_now().timestamp() + authentication.MEDIA_SIGNATURE_TTL.total_seconds()))
    signature = authentication.media_signature(user_id, filename, expires)
    query = urlencode({"owner": user_id, "expires": expires, "signature": signature})
    return f"{base}/reel-media/{int(reel_id)}?{query}"


# --------------------------------------------------
# HEALTH API
# --------------------------------------------------

@app.get("/api/health")
def health():
    return {
        "ok": True,
        "app": "TrendPilot AI 2.0",
        "database": "postgresql" if USE_POSTGRES else "sqlite",
        "media_storage": "postgresql_bytea" if media_storage.enabled() else "local_filesystem",
        "time": now().isoformat(),
        "timezone": str(TZ),
        "publishing": publishing_status(),
        "daily_target": DAILY_TARGET,
        "auto_publish": AUTO_PUBLISH
    }


@app.get("/api/scheduler/status")
def scheduler_status(user=Depends(require_user)):
    """Diagnostic endpoint: shows scheduler state, next publish run, and stuck posts."""
    current = now()
    jobs = []
    if scheduler.running:
        for job in scheduler.get_jobs():
            jobs.append({
                "id": job.id,
                "next_run_time": job.next_run_time.isoformat() if job.next_run_time else None,
                "trigger": str(job.trigger),
            })

    with connect() as c:
        due_count = c.execute(
            """
            SELECT COUNT(*) AS n FROM posts
            WHERE status IN ('approved','scheduled')
              AND scheduled_at IS NOT NULL
              AND scheduled_at <= ?
              AND approved_at IS NOT NULL AND rejected_at IS NULL
              AND explicitly_scheduled=1
              AND (instagram_id IS NULL OR TRIM(instagram_id)='')
            """,
            (current.isoformat(),),
        ).fetchone()["n"]

        stuck_count = c.execute(
            """
            SELECT COUNT(*) AS n FROM posts
            WHERE status='publishing'
              AND (instagram_id IS NULL OR TRIM(instagram_id)='')
              AND publishing_started_at <= ?
            """,
            ((current - timedelta(minutes=5)).isoformat(),),
        ).fetchone()["n"]

        upcoming = c.execute(
            """
            SELECT id, topic, scheduled_at, status, explicitly_scheduled, publish_attempts
            FROM posts
            WHERE status IN ('approved','scheduled')
              AND scheduled_at IS NOT NULL
              AND scheduled_at > ?
              AND approved_at IS NOT NULL AND rejected_at IS NULL
              AND explicitly_scheduled=1
              AND (instagram_id IS NULL OR TRIM(instagram_id)='')
            ORDER BY scheduled_at ASC
            LIMIT 10
            """,
            (current.isoformat(),),
        ).fetchall()

        recent_logs = c.execute(
            """
            SELECT post_id, event, detail, attempt, ig_user_id, instagram_id, created_at
            FROM publish_logs
            ORDER BY id DESC
            LIMIT 20
            """,
        ).fetchall()

    return {
        "ok": True,
        "scheduler_running": scheduler.running,
        "scheduler_enabled": SCHEDULER_ENABLED,
        "health_ping_enabled": HEALTH_PING_ENABLED,
        "time": current.isoformat(),
        "timezone": str(TZ),
        "posts_due_now": due_count,
        "posts_stuck_in_publishing": stuck_count,
        "jobs": jobs,
        "upcoming_posts": [dict(r) for r in upcoming],
        "recent_publish_logs": [dict(r) for r in recent_logs],
    }


@app.get("/api/posts/{post_id}/publish-logs")
def get_post_publish_logs(post_id: int, user=Depends(require_user)):
    """Return the durable publishing audit trail for a single post."""
    current_owner = owner_id(user)
    with connect() as c:
        exists = c.execute(
            "SELECT id FROM posts WHERE id=? AND owner_user_id=?",
            (post_id, current_owner),
        ).fetchone()
        if not exists:
            raise HTTPException(404, "Post not found.")
        rows = c.execute(
            """
            SELECT id, event, detail, attempt, ig_user_id, instagram_id, created_at
            FROM publish_logs
            WHERE post_id=? AND owner_user_id=?
            ORDER BY id ASC
            """,
            (post_id, current_owner),
        ).fetchall()
    return {"ok": True, "post_id": post_id, "logs": [dict(r) for r in rows]}


# --------------------------------------------------
# DASHBOARD API
# --------------------------------------------------

_dashboard_trends_cache_lock = threading.Lock()
_dashboard_trends_cache = {"expires_at": 0.0, "database_key": None, "trends": []}

# --------------------------------------------------
# DASHBOARD MEMORY CACHE
# Short-lived in-process cache so repeated dashboard opens within a session
# window are served from RAM and avoid a full DB round-trip.
# --------------------------------------------------

DASHBOARD_MEMORY_CACHE_TTL = 30  # seconds

_dashboard_memory_cache: dict = {}
_dashboard_memory_cache_lock = threading.Lock()


def _get_dashboard_cache(user_id: str):
    """Return the cached payload for user_id, or None if absent/expired."""
    with _dashboard_memory_cache_lock:
        entry = _dashboard_memory_cache.get(user_id)
        if entry is None:
            return None
        if time.monotonic() >= entry["expires_at"]:
            del _dashboard_memory_cache[user_id]
            return None
        return entry["payload"]


def _write_dashboard_cache(user_id: str, payload: dict) -> None:
    """Store payload in the memory cache for DASHBOARD_MEMORY_CACHE_TTL seconds."""
    with _dashboard_memory_cache_lock:
        _dashboard_memory_cache[user_id] = {
            "expires_at": time.monotonic() + DASHBOARD_MEMORY_CACHE_TTL,
            "payload": payload,
        }


def _invalidate_dashboard_cache(user_id: str) -> None:
    """Remove all account-scoped dashboard entries for a workspace owner."""
    owner_prefix = f"{user_id}:"
    with _dashboard_memory_cache_lock:
        for cache_key in tuple(_dashboard_memory_cache):
            if cache_key == user_id or cache_key.startswith(owner_prefix):
                _dashboard_memory_cache.pop(cache_key, None)


def _invalidate_dashboard_trends_cache():
    with _dashboard_trends_cache_lock:
        _dashboard_trends_cache["expires_at"] = 0.0


def _dashboard_trends():
    database_key = (str(DB), DATABASE_URL)
    with _dashboard_trends_cache_lock:
        if (_dashboard_trends_cache["database_key"] == database_key and
                time.monotonic() < _dashboard_trends_cache["expires_at"]):
            return [dict(item) for item in _dashboard_trends_cache["trends"]]
    # Do database access and processing outside the lock.
    with connect() as c:
        rows = c.execute(
            "SELECT * FROM trends ORDER BY discovered_at DESC,id DESC"
        ).fetchall()
    trends = diversify_topics(filter_software_it_topics(rows), limit=30)
    result = [dict(item) for item in trends]
    with _dashboard_trends_cache_lock:
        _dashboard_trends_cache["trends"] = result
        _dashboard_trends_cache["database_key"] = database_key
        _dashboard_trends_cache["expires_at"] = time.monotonic() + 60
    return [dict(item) for item in result]

def _account_post_filter(current_owner: str, active_id: str) -> tuple:
    """Return (WHERE-clause-fragment, params-tuple) that scopes posts to the
    active Instagram account within a workspace.

    When a workspace has multiple Instagram accounts the posts table stores
    each post's target via target_account_id.  We show a post on the active
    account when:
      • target_account_id matches the active account, OR
      • target_account_id is NULL (legacy / pre-multi-account rows) AND the
        active account is the workspace's first (primary) account — so legacy
        posts appear on exactly one account rather than leaking to all.

    When the workspace has only one account the filter reduces to
    owner_user_id = ? (unchanged behaviour).
    """
    all_ids = workspace_account_ids(current_owner)
    primary_id = all_ids[0] if all_ids else current_owner
    is_primary = (str(active_id) == str(primary_id))

    if len(all_ids) <= 1:
        # Single-account workspace — keep original behaviour.
        return "owner_user_id=?", (current_owner,)

    if is_primary:
        # Primary account: own posts + unclaimed legacy posts (NULL target).
        clause = (
            "owner_user_id=? AND "
            "(target_account_id=? OR target_account_id IS NULL)"
        )
        return clause, (current_owner, active_id)
    else:
        # Secondary account: only posts explicitly assigned to it.
        clause = "owner_user_id=? AND target_account_id=?"
        return clause, (current_owner, active_id)


@app.get("/api/dashboard")
def dashboard(user=Depends(require_user)):
    current_owner = owner_id(user)
    cur_active_id = active_account_id(user)
    current_day = now().date()

    # Serve from in-process memory cache when fresh to avoid a full DB
    # round-trip on every navigation back to the dashboard.
    dashboard_cache_key = f"{current_owner}:{cur_active_id}"
    cached_payload = _get_dashboard_cache(dashboard_cache_key)
    if cached_payload is not None:
        cached_payload = dict(cached_payload)
        cached_payload["cached"] = True
        return cached_payload

    post_filter, post_params = _account_post_filter(current_owner, cur_active_id)
    with connect() as c:
        posts = c.execute(
            f"""
            SELECT *
            FROM posts
            WHERE {post_filter}
            ORDER BY created_at DESC
            LIMIT 100
            """,
            post_params,
        ).fetchall()
        post_count_rows = c.execute(
            f"""
            SELECT status,COUNT(*) AS count,
                   SUM(CASE WHEN status IN ('approved','scheduled') AND scheduled_at IS NOT NULL
                            THEN 1 ELSE 0 END) AS scheduled_count
            FROM posts
            WHERE {post_filter}
            GROUP BY status
            """,
            post_params,
        ).fetchall()

        activity = c.execute(
            """
            SELECT *
            FROM activity
            WHERE owner_user_id=?
            ORDER BY id DESC
            LIMIT 8
            """,
            (current_owner,),
        ).fetchall()

        daily_rows = c.execute(
            f"""
            SELECT image_path
            FROM posts
            WHERE created_at>=? AND created_at<?
              AND {post_filter}
              AND caption IS NOT NULL
              AND TRIM(caption)!=''
            """,
            (current_day.isoformat(), (current_day + timedelta(days=1)).isoformat(), *post_params)
        ).fetchall()

        trend_refresh = c.execute(
            "SELECT value FROM automation_state WHERE key='trend_last_refresh'"
        ).fetchone()

        trend_state_rows = c.execute(
            "SELECT key,value,updated_at FROM automation_state "
            "WHERE key IN ('trend_discovery_status','trend_discovery_error')"
        ).fetchall()
        trend_state = {row["key"]: dict(row) for row in trend_state_rows}

        trend_refresh_at = (
            trend_refresh["value"] if trend_refresh else None
        )
        daily_run = c.execute(
            """
            SELECT status,started_at,completed_at,generated_count,error
            FROM daily_generation_runs
            WHERE run_date=?
            """,
            (f"{current_day.isoformat()}:{current_owner}",),
        ).fetchone()

        # Merged from the second connect() block — avoids an extra DB
        # connection open/close per dashboard request.
        instagram_auth = c.execute(
            "SELECT token_expires_at FROM instagram_accounts WHERE user_id=?",
            (cur_active_id,),
        ).fetchone()

    trends = _dashboard_trends()

    status_counts = {}
    scheduled_count = 0
    for row in post_count_rows:
        status = row["status"]
        status_counts[status] = int(row["count"] or 0)
        scheduled_count += int(row["scheduled_count"] or 0)
    counts = dict(status_counts)
    counts["total"] = sum(status_counts.values())
    counts["scheduled"] = scheduled_count
    counts["approved"] = status_counts.get("approved", 0)
    counts["published"] = status_counts.get("published", 0)
    counts["rejected"] = status_counts.get("rejected", 0)
    daily_count = sum(
        1 for row in daily_rows if _post_image_is_valid(row["image_path"])
    )
    image_usage = daily_image_generation_status(current_owner)
    instagram_status = "disconnected"
    if instagram_auth:
        expires_at = instagram_auth["token_expires_at"]
        instagram_status = (
            "authentication_expired"
            if expires_at and expires_at <= authentication.utc_iso()
            else "connected"
        )

    payload = {
        # Keep posts visible even if their image blob is unavailable.
        # The UI can display its image fallback, while status and post actions
        # remain accessible for recovery.
        "posts": [post_json(r) for r in posts[:100]],
        "trends": [
            {
                **dict(r),
                "display_title": display_title(r["topic"]),
                "score": (
                    int(r["score"])
                    if r["source"] == "Google Trends India"
                    and r["score"] is not None
                    and int(r["score"]) >= 100
                    else None
                ),
                "popularity": (
                    int(r["score"])
                    if r["source"] == "Google Trends India"
                    and r["score"] is not None
                    and int(r["score"]) >= 100
                    else None
                ),
                "popularity_source": (
                    "Google Trends approximate traffic"
                    if r["source"] == "Google Trends India"
                    and r["score"] is not None
                    and int(r["score"]) >= 100
                    else None
                ),
            }
            for r in trends
        ],
        "counts": counts,
        "activity": [dict(r) for r in activity],
        "health": publishing_status(),
        "timezone": str(TZ),
        "daily_generated": daily_count,
        "daily_target": DAILY_TARGET,
        "daily_image_usage": image_usage,
        "automation": {
            "enabled": bool(SCHEDULER_ENABLED and scheduler.running),
            "publishing_enabled": AUTO_PUBLISH,
            "timezone": str(TZ),
            "instagram_status": instagram_status,
            "image_provider": image_usage["provider"],
            "image_model": image_usage["model"],
        },
        "daily_run": dict(daily_run) if daily_run else None,
        "trend_last_refresh": trend_refresh_at,
        "trend_discovery": {
            "status": trend_state.get("trend_discovery_status", {}).get("value", "starting"),
            "updated_at": trend_state.get("trend_discovery_status", {}).get("updated_at"),
            "error": trend_state.get("trend_discovery_error", {}).get("value"),
        },
        "cached": False,
    }
    _write_dashboard_cache(dashboard_cache_key, payload)
    return payload


@app.get("/api/calendar/posts")
def calendar_posts(start: str, end: str, user=Depends(require_user)):
    current_owner = owner_id(user)
    cur_active_id = active_account_id(user)
    post_filter, post_params = _account_post_filter(current_owner, cur_active_id)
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
            f"""
            SELECT *
            FROM posts
            WHERE scheduled_at IS NOT NULL
              AND status IN ('approved','scheduled')
              AND {post_filter}
            ORDER BY scheduled_at ASC, id ASC
            """,
            post_params,
        ).fetchall()

    posts = []
    for row in rows:
        is_reel = row["post_type"] == "reel" and row["reel_id"]
        if is_reel:
            reel = _reel_record(int(row["reel_id"]), current_owner)
            if not reel.get("final_video_path") or not Path(reel["final_video_path"]).is_file():
                continue
        elif not _post_image_is_valid(row["image_path"]):
            continue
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
            if is_reel:
                post["image_url"] = None
                post["video_url"] = f"/api/reel-suggestions/{int(row['reel_id'])}/video?kind=final"
                try:
                    reel = _reel_record(int(row["reel_id"]), current_owner)
                    post["duration"] = reel_tools.probe_video_duration(reel["final_video_path"])
                except (KeyError, OSError, RuntimeError, ValueError):
                    post["duration"] = None
            posts.append(post)

    return {"start": start, "end": end, "timezone": str(TZ), "posts": posts}


def _graph_get(path: str, params: dict, token: str):
    if not token:
        return None, "The authenticated Instagram access token is missing."
    version = os.getenv("META_API_VERSION", "v26.0")
    try:
        response = requests.get(
            f"https://graph.facebook.com/{version}/{path}",
            params={**params, "access_token": token},
            timeout=45,
        )
        data = response.json()
        if not isinstance(data, dict):
            return None, "Instagram returned an invalid response from Meta."
        if not response.ok or data.get("error"):
            error = data.get("error") or {}
            message = str(error.get("message") or "Meta rejected the request.")
            message = message.replace(token, "[redacted]")
            message = re.sub(
                r"([?&]access_token=)[^&\s]+",
                r"\1[redacted]",
                message,
                flags=re.IGNORECASE,
            )
            code = error.get("code")
            return None, f"Instagram Graph API error {code or response.status_code}: {message}"
        return data, None
    except (requests.RequestException, ValueError):
        return None, "Instagram connection error while contacting Meta."


def _graph_get_all(path: str, params: dict, token: str):
    """Read every page from a Graph API edge using its after cursor."""
    rows = []
    cursor = None
    seen_cursors = set()
    while True:
        page_params = dict(params)
        if cursor:
            page_params["after"] = cursor
        page, error = _graph_get(path, page_params, token)
        if error:
            return {"data": rows}, error
        page = page if isinstance(page, dict) else {}
        data = page.get("data", [])
        if isinstance(data, list):
            rows.extend(item for item in data if isinstance(item, dict))
        paging = page.get("paging") or {}
        cursors = paging.get("cursors") or {}
        next_cursor = str(cursors.get("after") or "").strip()
        if not paging.get("next") or not next_cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    return {"data": rows}, None


def _metric_value(data, metric):
    item = next(
        (
            item for item in (data or {}).get("data", [])
            if item.get("name") == metric
        ),
        None,
    )
    if not item:
        return None
    total = item.get("total_value")
    if isinstance(total, dict):
        value = total.get("value")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
    values = item.get("values")
    if isinstance(values, list) and len(values) == 1:
        value = values[0].get("value")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
    return None


def _instagram_media(media_id: str, access_token: str, post_row=None, media=None):
    insights = {}
    unavailable = []
    if media is None:
        fields = (
            "id,caption,media_type,media_url,thumbnail_url,permalink,"
            "timestamp,like_count,comments_count"
        )
        media, media_error = _graph_get(media_id, {"fields": fields}, access_token)
    else:
        media_error = None
    media = media if isinstance(media, dict) else {}
    metric_names = MEDIA_INSIGHT_METRICS
    data, error = _graph_get(
        f"{media_id}/insights",
        {"metric": ",".join(metric_names), "period": "lifetime"},
        access_token,
    )
    if error:
        metric_responses = {}
        for metric in metric_names:
            metric_data, metric_error = _graph_get(
                f"{media_id}/insights",
                {"metric": metric, "period": "lifetime"},
                access_token,
            )
            metric_responses[metric] = (metric_data, metric_error)
    else:
        metric_responses = {metric: (data, None) for metric in metric_names}

    for metric, (metric_data, metric_error) in metric_responses.items():
        value = _metric_value(metric_data, metric)
        if value is not None:
            insights[metric] = value
        else:
            unavailable.append({
                "metric": metric,
                "reason": metric_error or "Instagram did not return this metric for this media.",
            })

    if post_row is not None:
        local = post_json(post_row)
        image_url = media.get("thumbnail_url") or media.get("media_url") or local.get("image_url")
        caption = media.get("caption") if media.get("caption") is not None else local.get("caption")
        published_at = media.get("timestamp") or local.get("published_at")
        topic = local.get("topic")
        post_id = local.get("id")
        category = local.get("category")
        hashtags = local.get("hashtags", [])
    else:
        image_url = media.get("media_url") or media.get("thumbnail_url")
        caption = media.get("caption")
        published_at = media.get("timestamp")
        topic = None
        post_id = None
        category = None
        hashtags = []

    return {
        "post_id": post_id,
        "topic": topic,
        "category": category,
        "hashtags": hashtags,
        "format": media.get("media_type"),
        "instagram_id": media_id,
        "caption": caption,
        "published_at": published_at,
        "image_url": image_url,
        "thumbnail_url": media.get("thumbnail_url"),
        "media_url": media.get("media_url"),
        "permalink": media.get("permalink"),
        "likes": media.get("like_count"),
        "comments": media.get("comments_count"),
        "insights": insights,
        "unavailable": unavailable,
        "api_error": media_error,
    }


def _deduplicate_instagram_posts(posts):
    unique = []
    seen = set()
    for post in posts or []:
        if not isinstance(post, dict):
            continue
        media_id = str(post.get("instagram_id") or "").strip()
        if media_id and media_id in seen:
            continue
        if media_id:
            seen.add(media_id)
        unique.append(post)
    return unique


def _media_metric_total(posts, metric, start, end):
    insight_metric = {"saves": "saved"}.get(metric, metric)
    uses_media_insights = metric in ("views", "shares", "saves")
    values = []
    for post in _deduplicate_instagram_posts(posts):
        published = _schedule_datetime(post.get("published_at"))
        if published is None or not start <= published <= end:
            continue
        value = (
            (post.get("insights") or {}).get(insight_metric)
            if uses_media_insights
            else post.get(metric)
        )
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not math.isfinite(value)
            or value < 0
        ):
            return None
        values.append(value)
    return sum(values) if values else None


def _performance_records(published_posts):
    records = []
    for post in _deduplicate_instagram_posts(published_posts):
        insights = post.get("insights") or {}
        records.append({
            "post_id": post.get("post_id"),
            "published_at": post.get("published_at"),
            "topic": post.get("topic"),
            "category": post.get("category"),
            "format": post.get("format"),
            "hashtags": post.get("hashtags") or [],
            "reach": insights.get("reach"),
            "impressions": insights.get("impressions"),
            "views": insights.get("views"),
            "total_interactions": insights.get("total_interactions"),
            "likes": post.get("likes"),
            "comments": post.get("comments"),
            "shares": insights.get("shares"),
            "saved": insights.get("saved"),
        })
    return records


def _records_have_metrics(records):
    metric_fields = (
        "reach", "impressions", "views", "total_interactions",
        "likes", "comments", "shares", "saved",
    )
    return any(
        isinstance(record.get(field), (int, float))
        and not isinstance(record.get(field), bool)
        and math.isfinite(record[field])
        and record[field] >= 0
        for record in records
        for field in metric_fields
    )


def _cache_instagram_performance(user_id, records):
    if not _records_have_metrics(records):
        return False
    with connect() as c:
        c.execute(
            """
            INSERT INTO instagram_performance_cache(owner_user_id,refreshed_at,posts_json)
            VALUES(?,?,?)
            ON CONFLICT(owner_user_id) DO UPDATE SET
                refreshed_at=excluded.refreshed_at,
                posts_json=excluded.posts_json
            """,
            (user_id, now().isoformat(), json.dumps(records)),
        )
    return True


def _local_published_records(user_id):
    with connect() as c:
        rows = c.execute(
            """
            SELECT p.*,t.category AS category
            FROM posts p
            LEFT JOIN trends t ON t.id=p.trend_id
            WHERE p.status='published'
              AND p.instagram_id IS NOT NULL AND TRIM(p.instagram_id)!=''
              AND p.owner_user_id=?
            ORDER BY p.published_at DESC,p.id DESC
            LIMIT 30
            """,
            (user_id,),
        ).fetchall()
    unique_rows = []
    seen_media_ids = set()
    for row in rows:
        media_id = str(row["instagram_id"] or "").strip()
        if media_id in seen_media_ids:
            continue
        seen_media_ids.add(media_id)
        unique_rows.append(row)
    rows = unique_rows
    return [
        {
            "topic": row["topic"],
            "category": row["category"],
            "format": None,
            "hashtags": post_json(row).get("hashtags", []),
            "reach": None,
            "impressions": None,
            "views": None,
            "total_interactions": None,
            "likes": None,
            "comments": None,
            "shares": None,
            "saved": None,
        }
        for row in rows
    ], rows


def _suggestion_performance(user_id):
    local_records, rows = _local_published_records(user_id)
    try:
        account = account_for_workspace(user_id, with_token=True)
        published = [
            _instagram_media(str(row["instagram_id"]), account["access_token"], row)
            for row in rows
        ]
        live_records = _performance_records(published)
        if _cache_instagram_performance(user_id, live_records):
            return live_records, "instagram_live"
    except HTTPException as exc:
        log(
            "suggestion_insights_unavailable",
            f"Using cached or historical data: {exc.detail}",
            user_id,
        )
    except Exception as exc:
        log(
            "suggestion_insights_error",
            f"Using cached or historical data: {exc}",
            user_id,
        )

    with connect() as c:
        cached = c.execute(
            """
            SELECT posts_json FROM instagram_performance_cache
            WHERE owner_user_id=?
            """,
            (user_id,),
        ).fetchone()
    if cached:
        try:
            cached_records = json.loads(cached["posts_json"])
            if isinstance(cached_records, list) and _records_have_metrics(cached_records):
                return cached_records, "instagram_cached"
        except (ValueError, TypeError):
            log("suggestion_cache_invalid", "Stored Instagram metric snapshot is invalid.", user_id)
    if local_records:
        return local_records, "historical_posts"
    return [], "trends_only"


INSIGHTS_CACHE_TTL = timedelta(minutes=15)
ACCOUNT_INSIGHT_METRICS = (
    "views",
    "reach",
    "accounts_engaged",
    "total_interactions",
)
MEDIA_INSIGHT_METRICS = ("views", "reach", "shares", "saved", "total_interactions")


def _follower_growth_value(data):
    item = next(
        (
            item for item in (data or {}).get("data", [])
            if item.get("name") == "follows_and_unfollows"
        ),
        None,
    )
    if not item:
        return None

    def net_change(value):
        if not isinstance(value, dict):
            return None
        follows = value.get("follower_count", value.get("follows"))
        unfollows = value.get("unfollower_count", value.get("unfollows"))
        if (
            isinstance(follows, (int, float))
            and not isinstance(follows, bool)
            and isinstance(unfollows, (int, float))
            and not isinstance(unfollows, bool)
        ):
            return follows - unfollows
        return None

    total = item.get("total_value")
    if isinstance(total, dict):
        change = net_change(total.get("value"))
        if change is not None:
            return change
    values = item.get("values")
    if isinstance(values, list):
        changes = [net_change(point.get("value")) for point in values]
        if changes and all(change is not None for change in changes):
            return sum(changes)
    return None


def _daily_post_performance(posts, start, end):
    grouped = {}
    metric_names = ("views", "likes", "comments")
    for post in _deduplicate_instagram_posts(posts):
        published_at = post.get("published_at")
        try:
            published = datetime.fromisoformat(str(published_at))
            if published.tzinfo is None:
                published = published.replace(tzinfo=TZ)
            else:
                published = published.astimezone(TZ)
        except (TypeError, ValueError):
            continue
        if not start.date() <= published.date() <= end.date():
            continue
        key = published.date().isoformat()
        grouped.setdefault(key, []).append(post)

    result = []
    for day in sorted(grouped):
        day_posts = grouped[day]
        point = {"date": day}
        for metric in metric_names:
            values = []
            for post in day_posts:
                value = (
                    post.get("insights", {}).get(metric)
                    if metric == "views"
                    else post.get(metric)
                )
                if (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(value)
                ):
                    values.append(value)
            point[metric] = sum(values) if len(values) == len(day_posts) else None
        result.append(point)
    return result


def _insight_time_ranges(since, until):
    max_range_seconds = 30 * 24 * 60 * 60
    ranges = []
    range_start = since
    while range_start <= until:
        range_end = min(range_start + max_range_seconds, until)
        ranges.append((range_start, range_end))
        range_start = range_end + 1
    return ranges


def _read_insights_cache(user_id, days):
    with connect() as c:
        row = c.execute(
            """
            SELECT refreshed_at,response_json
            FROM instagram_insights_cache
            WHERE owner_user_id=? AND days=?
            """,
            (user_id, days),
        ).fetchone()
    if not row:
        return None, None, False
    try:
        cached_at = datetime.fromisoformat(row["refreshed_at"])
        if cached_at.tzinfo is None:
            cached_at = cached_at.replace(tzinfo=TZ)
        payload = json.loads(row["response_json"])
        if not isinstance(payload, dict):
            raise ValueError("Cached Instagram Insights response is not an object.")
    except (TypeError, ValueError):
        log("instagram_insights_cache_invalid", "Stored Insights response is invalid.", user_id)
        return None, None, False
    return payload, cached_at, now() - cached_at <= INSIGHTS_CACHE_TTL


def _write_insights_cache(user_id, days, payload):
    with connect() as c:
        c.execute(
            """
            INSERT INTO instagram_insights_cache(owner_user_id,days,refreshed_at,response_json)
            VALUES(?,?,?,?)
            ON CONFLICT(owner_user_id,days) DO UPDATE SET
                refreshed_at=excluded.refreshed_at,
                response_json=excluded.response_json
            """,
            (user_id, days, payload["refreshed_at"], json.dumps(payload)),
        )


def _read_media_snapshot_cache(user_id):
    with connect() as c:
        row = c.execute(
            """
            SELECT refreshed_at,posts_json
            FROM instagram_media_snapshot_cache
            WHERE owner_user_id=?
            """,
            (user_id,),
        ).fetchone()
    if not row:
        return None, False
    try:
        cached_at = datetime.fromisoformat(row["refreshed_at"])
        if cached_at.tzinfo is None:
            cached_at = cached_at.replace(tzinfo=TZ)
        posts = json.loads(row["posts_json"])
        if not isinstance(posts, list):
            raise ValueError("Cached Instagram media snapshot is not a list.")
    except (TypeError, ValueError):
        log("instagram_media_cache_invalid", "Stored media snapshot is invalid.", user_id)
        return None, False
    return _deduplicate_instagram_posts(posts), now() - cached_at <= INSIGHTS_CACHE_TTL


def _write_media_snapshot_cache(user_id, posts):
    timestamp = now().isoformat()
    with connect() as c:
        c.execute(
            """
            INSERT INTO instagram_media_snapshot_cache(owner_user_id,refreshed_at,posts_json)
            VALUES(?,?,?)
            ON CONFLICT(owner_user_id) DO UPDATE SET
                refreshed_at=excluded.refreshed_at,
                posts_json=excluded.posts_json
            """,
            (user_id, timestamp, json.dumps(posts)),
        )


@app.get("/api/instagram/insights")
def instagram_insights(days: int = 30, refresh: bool = False, user=Depends(require_user)):
    current_owner = owner_id(user)
    requested_days = days if days in (7, 30, 90) else 30
    account = account_for_owner(active_account_id(user), with_token=True)
    account_id = str(account["user_id"])
    cached, _, cache_is_fresh = _read_insights_cache(account_id, requested_days)
    if cached and cached.get("metric_definition_version") != 3:
        cached = None
        cache_is_fresh = False
    if cached and cache_is_fresh and not refresh:
        cached["cached"] = True
        return cached

    token = account["access_token"]
    ig_user_id = account["ig_user_id"]
    end = now()
    start_date = end.date() - timedelta(days=requested_days - 1)
    start = datetime.combine(start_date, datetime.min.time()).replace(tzinfo=TZ)
    since = int(start.timestamp())
    until = int(end.timestamp())
    unavailable = []
    account_data, account_error = _graph_get(
        ig_user_id,
        {"fields": "id,username,name,profile_picture_url,followers_count,media_count"},
        token,
    )
    if account_error:
        if cached:
            cached["cached"] = True
            cached["stale"] = True
            cached["stale_reason"] = "Meta could not refresh this account; showing the last successful Instagram snapshot."
            return cached
        return {
            "connected": False,
            "reason": account_error,
            "account": None,
            "metrics": {},
            "published_posts": [],
            "performance": [],
            "refreshed_at": now().isoformat(),
            "unavailable": [{"metric": "account", "reason": account_error}],
            "requested_days": requested_days,
            "cached": False,
            "stale": False,
            "health": publishing_status(),
        }

    account_metrics = {}
    time_ranges = _insight_time_ranges(since, until)
    non_additive_metrics = {"reach", "accounts_engaged"}
    metric_totals = {metric: 0 for metric in ACCOUNT_INSIGHT_METRICS}
    metric_available = set(ACCOUNT_INSIGHT_METRICS)
    metric_errors = {}
    for range_start, range_end in time_ranges:
        requested_metrics = [
            metric for metric in ACCOUNT_INSIGHT_METRICS
            if len(time_ranges) == 1 or metric not in non_additive_metrics
        ]
        core_data, core_error = _graph_get(
            f"{ig_user_id}/insights",
            {
                "metric": ",".join(requested_metrics),
                "period": "day",
                "metric_type": "total_value",
                "since": range_start,
                "until": range_end,
            },
            token,
        )
        if core_error:
            core_responses = {}
            for metric in requested_metrics:
                metric_data, metric_error = _graph_get(
                    f"{ig_user_id}/insights",
                    {
                        "metric": metric,
                        "period": "day",
                        "metric_type": "total_value",
                        "since": range_start,
                        "until": range_end,
                    },
                    token,
                )
                core_responses[metric] = (metric_data, metric_error)
        else:
            core_responses = {
                metric: (core_data, None) for metric in requested_metrics
            }

        for metric in requested_metrics:
            metric_data, metric_error = core_responses[metric]
            value = _metric_value(metric_data, metric)
            if value is None:
                metric_available.discard(metric)
                metric_errors[metric] = (
                    metric_error
                    or "Instagram returned no data for this metric in the selected period."
                )
            elif metric in metric_available:
                metric_totals[metric] += value

    range_end = end.isoformat()
    for metric in ACCOUNT_INSIGHT_METRICS:
        if len(time_ranges) > 1 and metric in non_additive_metrics:
            unavailable.append({
                "metric": metric,
                "reason": (
                    "Instagram limits account insights to 30 days per request; "
                    "this unique-account metric cannot be summed across ranges."
                ),
            })
        elif metric in metric_available:
            account_metrics[metric] = [{
                "date": range_end,
                "value": metric_totals[metric],
            }]
        else:
            unavailable.append({
                "metric": metric,
                "reason": metric_errors.get(
                    metric,
                    "Instagram returned no data for this metric in the selected period.",
                ),
            })

    for metric in ("profile_views", "website_clicks"):
        total = 0
        available = True
        error_reason = None
        for range_start, range_end in time_ranges:
            metric_data, metric_error = _graph_get(
                f"{ig_user_id}/insights",
                {
                    "metric": metric,
                    "period": "day",
                    "metric_type": "total_value",
                    "since": range_start,
                    "until": range_end,
                },
                token,
            )
            value = _metric_value(metric_data, metric)
            if value is None:
                available = False
                error_reason = (
                    metric_error
                    or "Instagram returned no data for this metric in the selected period."
                )
                break
            total += value
        if available:
            account_metrics[metric] = [{"date": end.isoformat(), "value": total}]
        else:
            unavailable.append({"metric": metric, "reason": error_reason})

    follower_growth = 0
    follower_growth_available = True
    follower_growth_error = None
    for range_start, range_end in time_ranges:
        growth_data, growth_error = _graph_get(
            f"{ig_user_id}/insights",
            {
                "metric": "follows_and_unfollows",
                "period": "day",
                "metric_type": "total_value",
                "since": range_start,
                "until": range_end,
            },
            token,
        )
        value = _follower_growth_value(growth_data)
        if value is None:
            follower_growth_available = False
            follower_growth_error = (
                growth_error
                or "Instagram returned no data for this metric in the selected period."
            )
            break
        follower_growth += value
    if follower_growth_available:
        account_metrics["follower_growth"] = [{
            "date": end.isoformat(),
            "value": follower_growth,
        }]
    else:
        follower_count = (account_data or {}).get("followers_count")
        if isinstance(follower_count, (int, float)) and follower_count < 100:
            follower_growth_error = (
                "Instagram does not return follower-growth insights for accounts "
                "with fewer than 100 followers."
            )
        unavailable.append({
            "metric": "follower_growth",
            "reason": follower_growth_error,
        })

    if account_data is not None and account_data.get("followers_count") is None:
        unavailable.append({
            "metric": "total_followers",
            "reason": "Instagram did not return the account's follower count.",
        })
    if "total_interactions" in account_metrics and "reach" in account_metrics:
        interactions = account_metrics["total_interactions"][-1]["value"]
        reached = account_metrics["reach"][-1]["value"]
        if isinstance(reached, (int, float)) and reached > 0:
            account_metrics["engagement_rate"] = [{
                "date": range_end,
                "value": interactions / reached * 100,
            }]
        else:
            unavailable.append({
                "metric": "engagement_rate",
                "reason": "Engagement rate requires available interactions and non-zero accounts reached.",
            })
    else:
        unavailable.append({
            "metric": "engagement_rate",
            "reason": "Engagement rate requires both total interactions and accounts reached.",
        })

    unavailable.extend([
        {
            "metric": "impressions",
            "reason": "Instagram deprecated account-level impressions; use Views, which counts plays or displays.",
        },
    ])

    enriched_posts, media_cache_fresh = _read_media_snapshot_cache(account_id)
    media_count = account_data.get("media_count")
    if (
        enriched_posts is not None
        and isinstance(media_count, int)
        and media_count > len(enriched_posts)
    ):
        media_cache_fresh = False
    media_snapshot_stale = enriched_posts is not None and (not media_cache_fresh or refresh)
    media_error = None
    if enriched_posts is None or refresh or not media_cache_fresh:
        media_fields = (
            "id,caption,media_type,media_url,thumbnail_url,permalink,timestamp,"
            "like_count,comments_count,children{media_url,thumbnail_url,media_type}"
        )
        media_data, media_error = _graph_get_all(
            f"{ig_user_id}/media",
            {"fields": media_fields, "limit": 100},
            token,
        )
        media_rows = (media_data or {}).get("data", [])
        if not isinstance(media_rows, list):
            media_rows = []
        if media_error:
            unavailable.append({"metric": "recent_posts", "reason": media_error})
            if enriched_posts is None:
                enriched_posts = []
        else:
            unique_media_rows = []
            seen_media_ids = set()
            for media_row in media_rows:
                media_id = str(media_row.get("id") or "").strip()
                if media_id and media_id in seen_media_ids:
                    continue
                if media_id:
                    seen_media_ids.add(media_id)
                unique_media_rows.append(media_row)

            def load_media(row):
                return _instagram_media(str(row.get("id", "")), token, media=row)

            with ThreadPoolExecutor(max_workers=8) as executor:
                enriched_posts = list(executor.map(load_media, unique_media_rows))

            for post, source in zip(enriched_posts, unique_media_rows):
                children = source.get("children")
                child_rows = children.get("data", []) if isinstance(children, dict) else []
                if not post.get("image_url") and child_rows:
                    child = child_rows[0]
                    post["image_url"] = child.get("thumbnail_url") or child.get("media_url")
                if post.get("format") in ("VIDEO", "REELS"):
                    post["image_url"] = post.get("thumbnail_url") or post.get("image_url")
            _write_media_snapshot_cache(account_id, enriched_posts)

    enriched_posts = _deduplicate_instagram_posts(enriched_posts)
    daily_performance = _daily_post_performance(enriched_posts, start, end)
    for metric in ("likes", "comments", "shares", "saves"):
        total = _media_metric_total(enriched_posts, metric, start, end)
        if total is None:
            unavailable.append({
                "metric": metric,
                "reason": (
                    "Instagram did not return this media metric for every post "
                    "published in the selected date range."
                ),
            })
        else:
            account_metrics[metric] = [{
                "date": end.isoformat(),
                "value": total,
            }]
    _cache_instagram_performance(
        account_id,
        _performance_records(enriched_posts),
    )

    payload = {
        "metric_definition_version": 3,
        "connected": not account_error,
        "reason": account_error,
        "account": account_data,
        "metrics": account_metrics,
        "published_posts": [
            post for post in enriched_posts
        ],
        "performance": daily_performance,
        "refreshed_at": now().isoformat(),
        "unavailable": unavailable,
        "requested_days": requested_days,
        "cached": False,
        "stale": media_snapshot_stale and media_error is not None,
        "stale_reason": (
            "Meta could not refresh recent media; showing the last successful media snapshot."
            if media_snapshot_stale and media_error
            else None
        ),
        "health": publishing_status(),
    }
    _write_insights_cache(account_id, requested_days, payload)
    return payload


@app.get("/api/instagram/posts/{post_id}")
def instagram_post_insights(post_id: int, user=Depends(require_user)):
    current_owner = owner_id(user)
    account = account_for_owner(active_account_id(user), with_token=True)
    with connect() as c:
        row = c.execute(
            """
            SELECT *
            FROM posts
            WHERE id=? AND status='published' AND instagram_id IS NOT NULL
              AND owner_user_id=?
            """,
            (post_id, current_owner),
        ).fetchone()

    if not row:
        raise HTTPException(404, "Published Instagram post not found.")

    return _instagram_media(
        str(row["instagram_id"]), account["access_token"], row
    )


@app.delete("/api/posts/{post_key}/instagram")
def delete_instagram_post(post_key: str, user=Depends(require_user)):
    """Delete a successfully published post from Instagram before removing it locally."""
    post_key = str(post_key)
    current_owner = owner_id(user)
    account = account_for_owner(active_account_id(user), with_token=True)
    if not post_key.isdecimal():
        raise HTTPException(404, "Published Instagram post not found.")

    with connect() as c:
        row = c.execute(
            "SELECT id,status,instagram_id FROM posts WHERE id=? AND owner_user_id=?",
            (int(post_key), current_owner),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Published Instagram post not found.")
        if row["status"] != "published":
            raise HTTPException(409, "Only published Instagram posts can be deleted.")
        if not str(row["instagram_id"] or "").strip():
            raise HTTPException(409, "This post has no Instagram media ID. Nothing was deleted.")
        local_post_id = int(row["id"])
        media_id = str(row["instagram_id"]).strip()
        matching = c.execute(
            "SELECT id FROM posts WHERE owner_user_id=? AND instagram_id=? ORDER BY id LIMIT 2",
            (current_owner, media_id),
        ).fetchall()
        if len(matching) != 1 or int(matching[0]["id"]) != local_post_id:
            raise HTTPException(
                409,
                "More than one TrendPilot post is linked to this Instagram media. Resolve the duplicate records before deleting.",
            )

    version = os.getenv("META_API_VERSION", "v26.0")
    try:
        permission_response = requests.get(
            f"https://graph.facebook.com/{version}/me/permissions",
            params={"access_token": account["access_token"]},
            timeout=30,
        )
        permissions = permission_response.json()
        permission_error = (permissions.get("error") or {}) if isinstance(permissions, dict) else {}
        if not permission_response.ok or permission_error:
            if permission_error.get("code") == 190:
                raise HTTPException(401, "Instagram authorization expired. Reconnect the account and try again.")
            raise HTTPException(502, "Could not verify Instagram deletion permissions with Meta.")
        if not isinstance(permissions, dict):
            raise HTTPException(502, "Meta returned an invalid permission response.")
        permission_rows = permissions.get("data")
        if not isinstance(permission_rows, list):
            raise HTTPException(502, "Meta returned an invalid permission response.")
        granted = {
            item.get("permission") for item in permissions.get("data", [])
            if isinstance(item, dict) and item.get("status") == "granted"
        }
        missing_permissions = {"instagram_basic", "instagram_manage_contents"} - granted
        if missing_permissions:
            raise HTTPException(
                403,
                "Instagram deletion requires instagram_basic and instagram_manage_contents permissions. "
                "Update the Meta Login for Business configuration and reconnect.",
            )
        media_response = requests.get(
            f"https://graph.facebook.com/{version}/{media_id}",
            params={"fields": "id,username", "access_token": account["access_token"]},
            timeout=30,
        )
        media = media_response.json()
        media_error = (media.get("error") or {}) if isinstance(media, dict) else {}
        if not media_response.ok or media_error:
            if media_error.get("code") == 190:
                raise HTTPException(401, "Instagram authorization expired. Reconnect the account and try again.")
            if media_error.get("code") in (100, 803):
                raise HTTPException(404, "Instagram could not find this media for the connected account. Nothing was deleted.")
            raise HTTPException(502, "Could not verify that this Instagram media belongs to the connected account.")
        if not isinstance(media, dict):
            raise HTTPException(502, "Meta returned an invalid response while verifying media ownership.")
        expected_username = str(account.get("username") or "").strip().lstrip("@").casefold()
        actual_username = str(media.get("username") or "").strip().lstrip("@").casefold()
        if (str(media.get("id") or "") != media_id or not expected_username
                or not actual_username or actual_username != expected_username):
            raise HTTPException(403, "Instagram media ownership could not be verified for the connected account. Nothing was deleted.")
        response = requests.delete(
            f"https://graph.facebook.com/{version}/{media_id}",
            params={"access_token": account["access_token"]},
            timeout=30,
        )
        payload = response.json()
    except HTTPException as exc:
        _log_publishing_event(
            "instagram_post_delete_error",
            f"Post {post_key}: Meta deletion was not completed ({exc.status_code}).",
            current_owner,
        )
        raise
    except (requests.RequestException, ValueError) as exc:
        _log_publishing_event(
            "instagram_post_delete_error",
            f"Post {post_key}: Meta request or response could not be verified ({type(exc).__name__}).",
            current_owner,
        )
        raise HTTPException(502, "Could not contact Meta to verify permissions or confirm deletion. Try again.") from exc

    if not response.ok or (isinstance(payload, dict) and payload.get("error")):
        error = (payload.get("error") or {}) if isinstance(payload, dict) else {}
        code = error.get("code")
        message = str(error.get("message") or "Meta rejected the deletion request.")
        message = message.replace(account["access_token"], "[redacted]")
        if code in (190,):
            detail = "Instagram authorization expired. Reconnect the account and try again."
            status_code = 401
        elif code in (10, 200):
            detail = "Meta denied deletion. Check instagram_manage_contents access for this app/account."
            status_code = 403
        elif code in (100, 803):
            detail = "Instagram did not recognize this media ID or does not allow this media to be deleted."
            status_code = 422
        else:
            detail = f"Instagram deletion failed ({code or response.status_code}): {message[:400]}"
            status_code = 502
        _log_publishing_event(
            "instagram_post_delete_error",
            f"Post {post_key}: Meta rejected deletion ({code or response.status_code}).",
            current_owner,
        )
        raise HTTPException(status_code, detail)

    if not isinstance(payload, dict) or payload.get("success") is not True:
        _log_publishing_event(
            "instagram_post_delete_error",
            f"Post {post_key}: Meta did not confirm deletion.",
            current_owner,
        )
        raise HTTPException(502, "Instagram did not confirm deletion; the post remains in TrendPilot.")

    try:
        with connect() as c:
            deleted = c.execute(
                "DELETE FROM posts WHERE id=? AND owner_user_id=? AND status='published' AND instagram_id=?",
                (local_post_id, current_owner, media_id),
            )
            if deleted.rowcount != 1:
                raise HTTPException(409, "Instagram deleted the post, but its local record changed. Refresh the dashboard.")
    except HTTPException as exc:
        _log_publishing_event(
            "instagram_post_delete_error",
            f"Post {post_key}: Instagram deletion succeeded but local deletion was not confirmed ({exc.status_code}).",
            current_owner,
        )
        raise
    except Exception as exc:
        _log_publishing_event(
            "instagram_post_delete_error",
            f"Post {post_key}: Instagram deletion succeeded but local database deletion failed ({type(exc).__name__}).",
            current_owner,
        )
        raise HTTPException(503, "Instagram deleted the media, but TrendPilot could not confirm removing its local record. Refresh before retrying.") from exc
    log("instagram_post_deleted", f"Deleted Instagram media {media_id} and its TrendPilot record.", current_owner)
    return {"ok": True, "message": "Instagram post deleted successfully."}


def _claim_suggestion_generation(user_id, run_date):
    timestamp = now().isoformat()
    stale_before = (now() - SUGGESTION_RUN_STALE_AFTER).isoformat()
    with connect() as c:
        result = c.execute(
            """
            INSERT INTO suggestion_generation_runs(
                owner_user_id,run_date,status,started_at,updated_at,
                completed_at,generated_count,error
            )
            VALUES(?,?,'running',?,?,NULL,0,NULL)
            ON CONFLICT(owner_user_id,run_date) DO UPDATE SET
                status='running',
                started_at=excluded.started_at,
                updated_at=excluded.updated_at,
                completed_at=NULL,
                generated_count=0,
                error=NULL
            WHERE suggestion_generation_runs.status NOT IN ('running','complete')
               OR suggestion_generation_runs.updated_at<?
            """,
            (user_id, run_date, timestamp, timestamp, stale_before),
        )
    return result.rowcount == 1


def _recover_stale_suggestion_generation_runs(user_id=None, run_date=None):
    stale_before = (now() - SUGGESTION_RUN_STALE_AFTER).isoformat()
    clauses = ["status='running'", "updated_at<?"]
    parameters = [now().isoformat(), now().isoformat(), STALE_SUGGESTION_ERROR, stale_before]
    if user_id is not None:
        clauses.append("owner_user_id=?")
        parameters.append(user_id)
    if run_date is not None:
        clauses.append("run_date=?")
        parameters.append(run_date)
    with connect() as c:
        result = c.execute(
            """
            UPDATE suggestion_generation_runs
            SET status=CASE WHEN generated_count>0 THEN 'incomplete' ELSE 'failed' END,
                updated_at=?,completed_at=?,error=?
            WHERE """ + " AND ".join(clauses),
            tuple(parameters),
        )
    return result.rowcount


def _update_suggestion_generation(user_id, run_date, status, generated, error=None):
    timestamp = now().isoformat()
    with connect() as c:
        result = c.execute(
            """
            UPDATE suggestion_generation_runs
            SET status=?,updated_at=?,completed_at=?,generated_count=?,error=?
            WHERE owner_user_id=? AND run_date=? AND status='running'
            """,
            (
                status,
                timestamp,
                timestamp if status in ("complete", "incomplete", "failed") else None,
                generated,
                str(error)[:1000] if error else None,
                user_id,
                run_date,
            ),
        )
    return result.rowcount == 1


def _suggestion_performance_basis(analysis):
    if analysis.get("has_performance_data"):
        patterns = analysis.get("patterns") or {}
        labels = [
            f"{name}: {', '.join(patterns[name])}"
            for name in ("categories", "topics", "formats")
            if patterns.get(name)
        ]
        detail = "; ".join(labels)
        derived = (
            " A calculated interaction-to-reach rate was available for some "
            "posts."
            if "engagement_rate" in analysis.get("derived_metrics_available", [])
            else ""
        )
        source = (
            "cached actual Instagram Insights"
            if analysis.get("source") == "instagram_cached"
            else "actual Instagram Insights"
        )
        return (
            f"Uses {source} returned for recent published posts"
            + (f" and observed patterns ({detail})." if detail else ".")
            + derived
        )
    if analysis.get("source") == "historical_posts":
        return (
            "Uses historical published-post topics; Instagram performance metrics "
            "were unavailable, so no performance claim was made."
        )
    return (
        "Uses current trend topics only; Instagram performance metrics and "
        "historical post analytics were unavailable."
    )


def _performance_topic_candidates(analysis):
    if not analysis.get("has_performance_data"):
        return []

    patterns = analysis.get("patterns") or {}
    themes = patterns.get("topics") or patterns.get("categories") or []
    angles = (
        "a practical how-to for a new audience",
        "a people-centered story",
        "a concise myth-versus-fact treatment",
        "a behind-the-scenes perspective",
        "a real-world application",
    )
    return [
        {
            "id": None,
            "topic": theme,
            "source": (
                "Actual Instagram Insights identified this as a stronger "
                f"content theme. Create a fresh, original angle: {angle}."
            ),
            "url": "",
        }
        for theme in themes
        for angle in angles
    ]


def _start_suggestion_generation(user_id):
    if not acquire_process_lock():
        return False

    run_date = now().date().isoformat()
    handed_off = False
    try:
        if not _claim_suggestion_generation(user_id, run_date):
            return False
        try:
            worker = threading.Thread(
                target=_generate_suggestions_for_user,
                args=(user_id,),
                kwargs={
                    "lock_acquired": True,
                    "run_claimed": True,
                    "run_date": run_date,
                },
                daemon=True,
            )
            worker.start()
        except Exception as exc:
            _update_suggestion_generation(
                user_id, run_date, "failed", 0, str(exc)
            )
            raise
        handed_off = True
        return True
    finally:
        if not handed_off:
            release_process_lock()


def _generate_suggestions_for_user(
    user_id,
    lock_acquired=False,
    run_claimed=False,
    run_date=None,
):
    if not lock_acquired and not acquire_process_lock():
        log("suggestion_generation_skipped", "Another generation process is running.", user_id)
        return

    run_date = run_date or now().date().isoformat()
    generated = 0
    failures = 0
    try:
        if not run_claimed and not _claim_suggestion_generation(user_id, run_date):
            log("suggestion_generation_skipped", f"Daily suggestions for {run_date} are already complete or running.", user_id)
            return

        try:
            discover_and_store()
        except Exception as exc:
            log("suggestion_trend_refresh_error", str(exc), user_id)

        performance, source = _suggestion_performance(user_id)
        analysis = analyze_performance(performance, source)
        performance_basis = _suggestion_performance_basis(analysis)

        with connect() as c:
            existing = c.execute(
                """
                SELECT topic FROM posts WHERE owner_user_id=?
                UNION
                SELECT topic FROM suggested_posts WHERE owner_user_id=?
                """,
                (user_id, user_id),
            ).fetchall()
            today_count = c.execute(
                """
                SELECT COUNT(*) AS n FROM suggested_posts
                WHERE owner_user_id=? AND substr(created_at,1,10)=?
                """,
                (user_id, run_date),
            ).fetchone()["n"]
            trend_rows = c.execute(
                """
                SELECT id,topic,source,url,category,hashtags,discovered_at
                FROM trends
                ORDER BY discovered_at DESC,id DESC
                LIMIT 500
                """
            ).fetchall()
        trend_rows = diversify_topics(filter_software_it_topics(trend_rows), limit=200)

        generated = int(today_count)
        excluded_topics = [row["topic"] for row in existing]
        existing_topic_keys = {
            topic_key(row["topic"])
            for row in existing
            if str(row["topic"] or "").strip()
        }
        candidates = _performance_topic_candidates(analysis)
        ranked_trends = rank_trends(
            [dict(row) for row in trend_rows],
            excluded_topics,
        )
        candidates.extend(diversify_topics(ranked_trends, limit=200))

        evergreen_ideas = [
            "Practical tips for planning useful social media content",
            "A clear guide to building a consistent brand voice",
            "Turning common audience questions into helpful posts",
            "Authentic product photography ideas for small businesses",
            "Simple visual storytelling techniques for creators",
            "Behind-the-scenes content that builds audience trust",
            "Ways to make educational social posts more accessible",
            "A practical checklist for a consistent content calendar",
            "How to make product benefits clear without a hard sell",
            "Creating a recognizable visual style for a growing brand",
            "Thoughtful ways to invite meaningful audience conversation",
            "Repurposing one useful idea into several post formats",
        ]
        fallback_candidates = [
            {
                "id": None,
                "topic": idea,
                "source": "Evergreen content idea",
                "url": "",
            }
            for idea in evergreen_ideas
            if idea.casefold() not in {
                str(topic or "").strip().casefold()
                for topic in excluded_topics
            }
        ]
        candidates.extend(fallback_candidates)
        needed = max(0, SUGGESTED_POST_TARGET - generated)
        if needed == 0:
            _update_suggestion_generation(
                user_id, run_date, "complete", generated
            )
            return

        attempts_limit = max(SUGGESTED_POST_TARGET * 4, SUGGESTED_POST_TARGET)
        for candidate in candidates[:attempts_limit]:
            if generated >= SUGGESTED_POST_TARGET:
                break
            topic = str(candidate.get("topic") or "").strip()
            if not topic:
                continue
            _update_suggestion_generation(
                user_id, run_date, "running", generated
            )
            try:
                assets = generate_suggestion_assets(
                    topic,
                    candidate.get("source") or "",
                    analysis,
                    user_id,
                    generated + failures,
                )
                suggested_topic = str(assets.get("suggested_topic") or "").strip()
                suggested_topic_key = topic_key(suggested_topic)
                if not suggested_topic:
                    raise RuntimeError("AI returned no unique suggested topic.")
                if suggested_topic_key in existing_topic_keys:
                    raise RuntimeError(
                        "AI returned a suggested topic already used by this account."
                    )
                timestamp = now().isoformat()
                with connect() as c:
                    inserted = c.execute(
                        """
                        INSERT INTO suggested_posts(
                            owner_user_id,suggestion_key,trend_id,topic,source_url,
                            caption,hashtags,image_path,image_source_id,
                            photographer_name,photographer_url,image_source_url,
                            content_category,
                            visual_style,recommendation_reason,ai_reach_potential,
                            performance_source,performance_basis,status,
                            created_at,updated_at
                        )
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'suggested',?,?)
                        ON CONFLICT(owner_user_id,suggestion_key) DO NOTHING
                        """,
                        (
                            user_id,
                            suggested_topic_key,
                            candidate.get("id"),
                            suggested_topic,
                            candidate.get("url") or "",
                            assets["caption"],
                            json.dumps(assets["hashtags"]),
                            assets["image_path"],
                            assets["image_source_id"],
                            assets["photographer_name"],
                            assets["photographer_url"],
                            assets["image_source_url"],
                            assets["content_category"],
                            assets["visual_style"],
                            assets["recommendation_reason"],
                            assets["ai_reach_potential"],
                            source,
                            performance_basis,
                            timestamp,
                            timestamp,
                        ),
                    )
                if inserted.rowcount != 1:
                    continue
                generated += 1
                excluded_topics.append(topic)
                existing_topic_keys.add(suggested_topic_key)
                _update_suggestion_generation(
                    user_id, run_date, "running", generated
                )
                log("suggestion_created", topic, user_id)
            except Exception as exc:
                failures += 1
                _update_suggestion_generation(
                    user_id, run_date, "running", generated
                )
                log("suggestion_generation_error", f"{topic}: {exc}", user_id)
                if getattr(exc, "permanent", False):
                    log("suggestion_generation_permanent_error", str(exc)[:500], user_id)
                    break
                if any(
                    marker in str(exc).casefold()
                    for marker in ("quota", "rate limited", "daily image limit")
                ):
                    log("suggestion_generation_paused", str(exc)[:500], user_id)
                    break

        complete = generated >= SUGGESTED_POST_TARGET
        error = None
        if not complete:
            if failures:
                error = (
                    f"Generated {generated} of {SUGGESTED_POST_TARGET} suggestions; "
                    f"{failures} generation attempts failed."
                )
            else:
                error = (
                    f"Generated {generated} of {SUGGESTED_POST_TARGET} suggestions; "
                    "no eligible topics were available."
                )
        _update_suggestion_generation(
            user_id,
            run_date,
            "complete" if complete else ("failed" if generated == 0 else "incomplete"),
            generated,
            error,
        )
        log(
            "suggestion_generation_completed",
            f"Created={generated}, failed={failures}, target={SUGGESTED_POST_TARGET}.",
            user_id,
        )
    except Exception as exc:
        _update_suggestion_generation(
            user_id, run_date, "failed", generated, str(exc)
        )
        log("suggestion_generation_failed", str(exc), user_id)
    finally:
        release_process_lock()


def _suggestion_row(suggestion_id, user_id):
    with connect() as c:
        row = c.execute(
            """
            SELECT * FROM suggested_posts
            WHERE id=? AND owner_user_id=?
            """,
            (suggestion_id, user_id),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Suggested post not found.")
    return dict(row)


def _suggestion_image_exists(image_path):
    image_path = str(image_path or "")
    if image_path.startswith("https://"):
        return _post_image_is_valid(image_path)
    if not image_path.startswith("/media/"):
        return False
    return _post_image_is_valid(image_path)


def _ensure_suggestion_post(suggestion, user_id, initial_status):
    if not _suggestion_image_exists(suggestion.get("image_path")):
        raise HTTPException(
            409,
            "The generated image is no longer available. Reject this suggestion and generate a new one.",
        )
    with connect() as c:
        locked = c.execute(
            """
            UPDATE suggested_posts SET updated_at=updated_at
            WHERE id=? AND owner_user_id=? AND status!='rejected'
            """,
            (suggestion["id"], user_id),
        )
        if locked.rowcount != 1:
            current = c.execute(
                "SELECT status FROM suggested_posts WHERE id=? AND owner_user_id=?",
                (suggestion["id"], user_id),
            ).fetchone()
            if not current:
                raise HTTPException(404, "Suggested post not found.")
            raise HTTPException(409, "Rejected suggestions cannot be approved or published.")
        c.execute(
            """
            INSERT INTO posts(
                trend_id,topic,caption,hashtags,image_path,source_url,
                scheduled_at,status,created_at,owner_user_id,suggestion_id
            )
            VALUES(?,?,?,?,?,?,NULL,?,?,?,?)
            ON CONFLICT(suggestion_id) DO NOTHING
            """,
            (
                suggestion.get("trend_id"),
                suggestion["topic"],
                suggestion["caption"],
                suggestion["hashtags"],
                suggestion["image_path"],
                suggestion.get("source_url") or "",
                initial_status,
                suggestion["created_at"],
                user_id,
                suggestion["id"],
            ),
        )
        post = c.execute(
            """
            SELECT id,status FROM posts
            WHERE suggestion_id=? AND owner_user_id=?
            """,
            (suggestion["id"], user_id),
        ).fetchone()
    if not post:
        raise HTTPException(500, "Could not link the suggestion to a post.")
    return dict(post)


@app.get("/api/suggested-posts")
def list_suggested_posts(user=Depends(require_user)):
    current_owner = owner_id(user)
    run_date = now().date().isoformat()
    _recover_stale_suggestion_generation_runs(current_owner, run_date)
    with connect() as c:
        rows = c.execute(
            """
            SELECT s.*,p.id AS linked_post_id,p.status AS post_status,
                   p.scheduled_at AS post_scheduled_at,p.error AS post_error
            FROM suggested_posts s
            LEFT JOIN posts p
              ON p.suggestion_id=s.id AND p.owner_user_id=s.owner_user_id
            WHERE s.owner_user_id=?
            ORDER BY s.created_at DESC,s.id DESC
            """,
            (current_owner,),
        ).fetchall()
        run = c.execute(
            """
            SELECT status,started_at,updated_at,completed_at,
                   generated_count,error
            FROM suggestion_generation_runs
            WHERE owner_user_id=? AND run_date=?
            """,
            (current_owner, run_date),
        ).fetchone()

    suggestions = []
    for row in rows:
        if not _suggestion_image_exists(row["image_path"]):
            continue
        item = post_json(row, preserve_content=True)
        item["suggestion_status"] = row["status"]
        item["status"] = row["post_status"] or row["status"]
        item["post_id"] = row["linked_post_id"]
        item["scheduled_at"] = row["post_scheduled_at"]
        item["post_error"] = row["post_error"]
        suggestions.append(item)
    return {
        "suggestions": suggestions,
        "generation": dict(run) if run else None,
    }


@app.post("/api/suggested-posts/generate")
def start_suggested_post_generation(user=Depends(require_user)):
    current_owner = owner_id(user)
    run_date = now().date().isoformat()
    _recover_stale_suggestion_generation_runs(current_owner, run_date)
    started = _start_suggestion_generation(current_owner)
    with connect() as c:
        run = c.execute(
            """
            SELECT status,started_at,updated_at,completed_at,
                   generated_count,error
            FROM suggestion_generation_runs
            WHERE owner_user_id=? AND run_date=?
            """,
            (current_owner, run_date),
        ).fetchone()

    if started:
        return {
            "ok": True,
            "message": "Suggested post generation started.",
            "generation": dict(run) if run else {"status": "running"},
        }
    if run and run["status"] in ("running", "complete"):
        return {
            "ok": True,
            "message": (
                "Suggested post generation is already running."
                if run["status"] == "running"
                else "Today's suggested posts are already complete."
            ),
            "generation": dict(run),
        }
    raise HTTPException(
        409,
        "Another content-generation process is active. Try again shortly.",
    )


@app.post("/api/suggested-posts/{suggestion_id}/approve")
def approve_suggestion(suggestion_id: int, user=Depends(require_user)):
    current_owner = owner_id(user)
    suggestion = _suggestion_row(suggestion_id, current_owner)
    if suggestion["status"] == "rejected":
        raise HTTPException(409, "Rejected suggestions cannot be approved.")

    post = _ensure_suggestion_post(suggestion, current_owner, "pending_approval")
    result = approve_post(int(post["id"]), user)
    with connect() as c:
        c.execute(
            """
            UPDATE suggested_posts SET status='approved',updated_at=?
            WHERE id=? AND owner_user_id=? AND status!='rejected'
            """,
            (now().isoformat(), suggestion_id, current_owner),
        )
    return {
        "ok": True,
        "status": result["status"],
        "post_id": int(post["id"]),
        "scheduled_at": result.get("scheduled_at"),
        "message": result["message"],
    }


@app.post("/api/suggested-posts/{suggestion_id}/reject")
def reject_suggestion(suggestion_id: int, user=Depends(require_user)):
    current_owner = owner_id(user)
    suggestion = _suggestion_row(suggestion_id, current_owner)
    if suggestion["status"] == "rejected":
        return {"ok": True, "status": "rejected"}

    with connect() as c:
        locked = c.execute(
            """
            UPDATE suggested_posts SET updated_at=updated_at
            WHERE id=? AND owner_user_id=?
            """,
            (suggestion_id, current_owner),
        )
        if locked.rowcount != 1:
            raise HTTPException(404, "Suggested post not found.")
        post = c.execute(
            """
            SELECT id,status FROM posts
            WHERE suggestion_id=? AND owner_user_id=?
            """,
            (suggestion_id, current_owner),
        ).fetchone()
        if post and post["status"] not in (
            "pending_approval", "approved", "scheduled", "rejected"
        ):
            raise HTTPException(409, "This post can no longer be rejected.")
        c.execute(
            """
            UPDATE suggested_posts SET status='rejected',updated_at=?
            WHERE id=? AND owner_user_id=? AND status!='rejected'
            """,
            (now().isoformat(), suggestion_id, current_owner),
        )
    if post and post["status"] in ("pending_approval", "approved", "scheduled", "failed"):
        try:
            reject_post(int(post["id"]), user)
        except HTTPException:
            with connect() as c:
                c.execute(
                    """
                    UPDATE suggested_posts SET status=?,updated_at=?
                    WHERE id=? AND owner_user_id=? AND status='rejected'
                    """,
                    (
                        suggestion["status"],
                        now().isoformat(),
                        suggestion_id,
                        current_owner,
                    ),
                )
            raise
    return {"ok": True, "status": "rejected"}


@app.post("/api/suggested-posts/{suggestion_id}/publish-now")
def publish_suggestion_now(suggestion_id: int, user=Depends(require_user)):
    current_owner = owner_id(user)
    suggestion = _suggestion_row(suggestion_id, current_owner)
    if suggestion["status"] == "rejected":
        raise HTTPException(409, "Rejected suggestions cannot be published.")

    post = _ensure_suggestion_post(suggestion, current_owner, "approved")
    if post["status"] in ("pending_approval", "approved"):
        with connect() as c:
            updated = c.execute(
                """
                UPDATE posts SET status='approved',approved_at=COALESCE(approved_at,?),error=NULL
                WHERE id=? AND owner_user_id=? AND status IN ('pending_approval','approved')
                """,
                (now().isoformat(), post["id"], current_owner),
            )
        if updated.rowcount != 1:
            raise HTTPException(409, "Post status changed before publishing.")
    elif post["status"] not in ("approved", "scheduled", "failed"):
        raise HTTPException(409, "This suggested post is not eligible for publishing.")

    with connect() as c:
        c.execute(
            """
            UPDATE suggested_posts SET status='approved',updated_at=?
            WHERE id=? AND owner_user_id=? AND status!='rejected'
            """,
            (now().isoformat(), suggestion_id, current_owner),
        )
    return publish_now_immediately(int(post["id"]), user)


# --------------------------------------------------
# MANUAL AUTOPILOT TRIGGER
# --------------------------------------------------

def _post_batch_snapshot(user_id: str) -> dict:
    key = str(user_id)
    with _manual_post_jobs_lock:
        batch = _manual_post_batches.get(key)
        if batch:
            items = [dict(item) for item in batch.get("items", [])]
            return {
                "kind": "posts",
                "status": batch.get("status", "idle"),
                "target": int(batch.get("target") or DAILY_TARGET),
                "existing_before": int(batch.get("existing_before") or 0),
                "completed": int(batch.get("completed") or 0),
                "failed": int(batch.get("failed") or 0),
                "total": int(batch.get("total") or DAILY_TARGET),
                "started_at": batch.get("started_at"),
                "updated_at": batch.get("updated_at"),
                "completed_at": batch.get("completed_at"),
                "error": batch.get("error"),
                "items": items,
            }
    return {
        "kind": "posts",
        "status": "idle",
        "target": DAILY_TARGET,
        "existing_before": 0,
        "completed": 0,
        "failed": 0,
        "total": DAILY_TARGET,
        "started_at": None,
        "updated_at": None,
        "completed_at": None,
        "error": None,
        "items": [],
    }


def _reel_batch_snapshot(user_id: str) -> dict:
    key = str(user_id)
    with _manual_reel_batch_lock:
        batch = _manual_reel_batches.get(key)
        if batch:
            items = [dict(item) for item in batch.get("items", [])]
            return {
                "kind": "reels",
                "status": batch.get("status", "idle"),
                "target": int(batch.get("target") or REEL_DAILY_TARGET),
                "existing_before": int(batch.get("existing_before") or 0),
                "completed": int(batch.get("completed") or 0),
                "failed": int(batch.get("failed") or 0),
                "total": int(batch.get("total") or REEL_DAILY_TARGET),
                "started_at": batch.get("started_at"),
                "updated_at": batch.get("updated_at"),
                "completed_at": batch.get("completed_at"),
                "error": batch.get("error"),
                "items": items,
            }
    return {
        "kind": "reels",
        "status": "idle",
        "target": REEL_DAILY_TARGET,
        "existing_before": 0,
        "completed": 0,
        "failed": 0,
        "total": REEL_DAILY_TARGET,
        "started_at": None,
        "updated_at": None,
        "completed_at": None,
        "error": None,
        "items": [],
    }


def _is_permanent_generation_error(exc: Exception) -> bool:
    if getattr(exc, "permanent", False) or getattr(exc, "quota_exhausted", False):
        return True
    status = getattr(exc, "status_code", None)
    if status is None:
        match = re.search(r"\bHTTP\s+(\d{3})\b", str(exc), re.IGNORECASE)
        status = int(match.group(1)) if match else None
    if status in (400, 401, 402, 403, 404, 422):
        return True
    message = str(exc).casefold()
    return "daily image limit" in message or "quota exhausted" in message


def _is_retryable_generation_error(exc: Exception) -> bool:
    if _is_permanent_generation_error(exc):
        return False
    status = getattr(exc, "status_code", None)
    if status in (429, 500, 502, 503, 504):
        return True
    if isinstance(exc, (TimeoutError, ConnectionError, requests.RequestException)):
        return True
    message = str(exc).casefold()
    return any(token in message for token in ("timeout", "timed out", "temporarily", "connection", "502", "503", "504"))


def generate_extra_post_worker(user_id, target=None):
    batch_target = max(1, min(DAILY_TARGET, int(target if target is not None else DAILY_TARGET)))
    run_date = now().date().isoformat()
    started_at = now().isoformat()

    def _set_batch(**updates):
        with _manual_post_jobs_lock:
            current = _manual_post_batches.setdefault(str(user_id), {
                "status": "running",
                "target": batch_target,
                "existing_before": 0,
                "completed": 0,
                "failed": 0,
                "total": batch_target,
                "started_at": started_at,
                "updated_at": started_at,
                "completed_at": None,
                "error": None,
                "items": [],
            })
            current.update(updates)
            current["updated_at"] = now().isoformat()

    if not acquire_process_lock():
        _set_batch(status="failed", error="Another generation process is running.", completed_at=now().isoformat())
        log("extra_post", "Another generation process is running.", user_id)
        return

    created = 0
    failed = 0
    existing_today = 0
    items = []
    batch_error = None

    try:
        _set_batch(status="running", error=None, completed_at=None, items=[])
        try:
            discover_and_store()
        except Exception as exc:
            log("trend_discovery_error", str(exc), user_id)

        with connect() as c:
            existing_rows_today = c.execute(
                """
                SELECT image_path
                FROM posts
                WHERE substr(created_at,1,10)=?
                  AND owner_user_id=?
                  AND caption IS NOT NULL
                  AND TRIM(caption)!=''
                """,
                (run_date, user_id),
            ).fetchall()
            trends = diversify_topics(filter_software_it_topics(c.execute("""
                SELECT *
                FROM trends
                ORDER BY discovered_at DESC,id DESC
                LIMIT 300
            """).fetchall()), limit=150)
            trends = [dict(trend) for trend in trends if valid_article_url(trend.get("url"))]
            existing_rows = c.execute(
                "SELECT topic,image_path FROM posts WHERE owner_user_id=?",
                (user_id,),
            ).fetchall()

        existing_today = sum(
            1 for row in existing_rows_today
            if _post_image_is_valid(row["image_path"])
        )
        needed = max(0, batch_target - existing_today)
        usage = daily_image_generation_status(user_id)
        remaining_quota = max(0, int(usage.get("remaining", 0)))
        planned = min(needed, remaining_quota)

        if needed == 0:
            _set_batch(
                status="completed",
                existing_before=existing_today,
                completed=0,
                failed=0,
                total=batch_target,
                completed_at=now().isoformat(),
                error=None,
                items=[],
            )
            log("post_batch_complete", f"Daily target already met ({existing_today}/{batch_target}).", user_id)
            return

        if planned == 0:
            batch_error = "Daily image generation limit reached. Try again after the daily reset."
            _set_batch(
                status="failed",
                existing_before=existing_today,
                completed=0,
                failed=needed,
                total=batch_target,
                completed_at=now().isoformat(),
                error=batch_error,
                items=[],
            )
            log("post_batch_quota", batch_error, user_id)
            return

        if not trends:
            raise RuntimeError("No eligible trends available.")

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

        candidates = []
        seen_topics = set(existing_topics)
        for trend in trends:
            topic = str(trend.get("topic") or "").strip()
            key = topic.casefold()
            if not topic or key in seen_topics:
                continue
            seen_topics.add(key)
            candidates.append(trend)

        if not candidates:
            raise RuntimeError("No new unique trends are available. Refresh trends and try again.")

        _set_batch(
            status="running",
            existing_before=existing_today,
            completed=0,
            failed=0,
            total=batch_target,
            items=items,
        )

        max_attempts = max(planned * 3, planned)
        attempts = 0
        stop_batch = False

        for trend in candidates:
            if created >= planned or attempts >= max_attempts or stop_batch:
                break
            trend_id = trend.get("id")
            topic = str(trend.get("topic") or "").strip()
            if not topic or topic.casefold() in existing_topics:
                continue
            if trend_id and not claim_trend_generation(user_id, trend_id):
                continue

            attempts += 1
            item = {
                "index": len(items) + 1,
                "trend_id": trend_id,
                "topic": topic,
                "status": "generating",
                "post_id": None,
                "attempts": 0,
                "error": None,
            }
            items.append(item)
            _set_batch(completed=created, failed=failed, items=list(items))

            source_context = "\n".join(part for part in (
                str(trend.get("source") or "").strip(),
                f"Article summary: {str(trend.get('summary') or '').strip()}" if trend.get("summary") else "",
                f"Original article URL: {str(trend.get('url') or '').strip()}" if trend.get("url") else "",
            ) if part)

            last_exc = None
            post_saved = False
            for retry_index in range(2):
                item["attempts"] = retry_index + 1
                try:
                    draft = generate_draft_assets(
                        topic,
                        source_context,
                        excluded_images=existing_images,
                        user_id=user_id,
                        enforce_limit=True,
                    )
                    with connect() as c:
                        inserted = c.execute(
                            """
                            INSERT INTO posts(
                                trend_id, topic, caption, hashtags,
                                image_path, source_url, scheduled_at, status, created_at,
                                owner_user_id
                            )
                            VALUES(?,?,?,?,?,?,NULL,?,?,?) RETURNING id
                            """,
                            (
                                trend_id,
                                topic,
                                draft["caption"],
                                json.dumps(draft["hashtags"]),
                                draft["image_path"],
                                trend.get("url"),
                                "pending_approval",
                                now().isoformat(),
                                user_id,
                            ),
                        )
                        post_id = inserted.fetchone()["id"]
                        if trend_id:
                            finish_trend_generation(user_id, trend_id, post_id=post_id, connection=c)
                    if trend_id:
                        with connect() as c:
                            c.execute("UPDATE trends SET processed=1 WHERE id=?", (trend_id,))
                    created += 1
                    existing_topics.add(topic.casefold())
                    existing_images.add(str(draft["image_path"]))
                    item["status"] = "pending_approval"
                    item["post_id"] = int(post_id)
                    item["error"] = None
                    post_saved = True
                    log("extra_post_created", f"Post {existing_today + created}/{batch_target}: {topic}", user_id)
                    break
                except Exception as exc:
                    last_exc = exc
                    if retry_index == 0 and _is_retryable_generation_error(exc):
                        time.sleep(1.5)
                        continue
                    break

            if not post_saved and last_exc is not None:
                failed += 1
                item["status"] = "failed"
                item["error"] = str(last_exc)[:400]
                if trend_id:
                    finish_trend_generation(user_id, trend_id, error=last_exc)
                log("extra_post_attempt_error", f"{topic}: {last_exc}", user_id)
                if _is_permanent_generation_error(last_exc):
                    batch_error = str(last_exc)[:500]
                    stop_batch = True

            _set_batch(completed=created, failed=failed, error=batch_error, items=list(items))

        total_today = existing_today + created
        if total_today >= batch_target:
            final_status = "completed"
        elif created > 0:
            final_status = "partial"
            if not batch_error:
                batch_error = f"Generated {created} of {needed} remaining posts. Retry to generate the rest."
        else:
            final_status = "failed"
            if not batch_error:
                batch_error = "Could not generate posts for this batch."

        _set_batch(
            status=final_status,
            existing_before=existing_today,
            completed=created,
            failed=failed,
            total=batch_target,
            error=batch_error,
            completed_at=now().isoformat(),
            items=list(items),
        )
        log("post_batch_finished", f"status={final_status} created={created} existing={existing_today} failed={failed}", user_id)
    except Exception as exc:
        batch_error = str(exc)[:500]
        _set_batch(
            status="partial" if created > 0 else "failed",
            existing_before=existing_today,
            completed=created,
            failed=max(failed, 1 if created == 0 else failed),
            total=batch_target,
            error=batch_error,
            completed_at=now().isoformat(),
            items=list(items),
        )
        log("extra_post_error", str(exc), user_id)
    finally:
        release_process_lock()


@app.get("/api/posts/generation-batch/status")
def post_generation_batch_status(user=Depends(require_user)):
    current_owner = owner_id(user)
    snapshot = _post_batch_snapshot(current_owner)
    run_date = now().date().isoformat()
    with connect() as c:
        rows = c.execute(
            "SELECT image_path FROM posts WHERE substr(created_at,1,10)=? AND owner_user_id=? "
            "AND caption IS NOT NULL AND TRIM(caption)!=''",
            (run_date, current_owner),
        ).fetchall()
    snapshot["generated_today"] = sum(1 for row in rows if _post_image_is_valid(row["image_path"]))
    snapshot["daily_target"] = DAILY_TARGET
    snapshot["image_usage"] = daily_image_generation_status(current_owner)
    return snapshot


@app.post("/api/posts/generate-extra")
def generate_extra_post(user=Depends(require_user)):
    current_owner = owner_id(user)
    usage = daily_image_generation_status(current_owner)
    if not usage.get("configured"):
        raise HTTPException(503, "Configure the existing Cloudflare Workers AI FLUX credentials before generating posts.")
    if int(usage.get("remaining", 0)) < 1:
        raise HTTPException(429, "Daily image generation limit reached. Try again after the daily reset.")
    try:
        if shutil.disk_usage(OUTPUTS).free < 100 * 1024 * 1024:
            raise HTTPException(507, "At least 100 MB of local free storage is required before generating a post.")
    except OSError as exc:
        raise HTTPException(503, "Local storage capacity could not be checked.") from exc
    with _manual_post_jobs_lock:
        if current_owner in _manual_post_jobs:
            raise HTTPException(409, "Post generation is already running for this account.")
        _manual_post_jobs.add(current_owner)
        started_at = now().isoformat()
        _manual_post_batches[current_owner] = {
            "status": "running",
            "target": DAILY_TARGET,
            "existing_before": 0,
            "completed": 0,
            "failed": 0,
            "total": DAILY_TARGET,
            "started_at": started_at,
            "updated_at": started_at,
            "completed_at": None,
            "error": None,
            "items": [],
        }

    def run_manual_post():
        try:
            generate_extra_post_worker(current_owner, target=DAILY_TARGET)
        finally:
            with _manual_post_jobs_lock:
                _manual_post_jobs.discard(current_owner)

    try:
        threading.Thread(target=run_manual_post, name=f"post-batch-{current_owner}", daemon=True).start()
    except Exception as exc:
        with _manual_post_jobs_lock:
            _manual_post_jobs.discard(current_owner)
            _manual_post_batches.pop(current_owner, None)
        raise HTTPException(503, "Post generation could not start. Please retry.") from exc
    return {
        "started": True,
        "target": DAILY_TARGET,
        "message": f"Generating up to {DAILY_TARGET} daily posts in a batch.",
        "batch": _post_batch_snapshot(current_owner),
    }


@app.get("/api/image-generation/status")
def image_generation_status(user=Depends(require_user)):
    return daily_image_generation_status(owner_id(user))


@app.post("/api/posts/generate-daily")
def generate_daily_posts(user=Depends(require_user)):
    current_owner = owner_id(user)
    run_date = now().date().isoformat()
    with connect() as c:
        row = c.execute(
            "SELECT status FROM daily_generation_runs WHERE run_date=?",
            (f"{run_date}:{current_owner}",),
        ).fetchone()
    if row and row["status"] == "running":
        return {"started": False, "message": "Daily generation is already running."}
    threading.Thread(
        target=_autopilot_for_user,
        args=(current_owner,),
        name=f"daily-post-generation-{current_owner}",
        daemon=True,
    ).start()
    return {
        "started": True,
        "target": DAILY_IMAGE_LIMIT,
        "message": "Daily trend and RSS post generation started.",
    }


def _read_generated_image_zip(payload):
    if len(payload) > 100 * 1024 * 1024:
        raise ValueError("ZIP uploads must be 100 MB or smaller.")
    try:
        archive = zipfile.ZipFile(io.BytesIO(payload))
    except (zipfile.BadZipFile, OSError) as exc:
        raise ValueError("The uploaded file is not a valid ZIP archive.") from exc
    with archive:
        entries = [item for item in archive.infolist() if not item.is_dir()]
        if len(entries) > 32:
            raise ValueError("A ZIP can contain at most 15 images and its manifest.")
        files = {}
        manifest_data = None
        total_size = 0
        for item in entries:
            name = item.filename.replace("\\", "/")
            basename = Path(name).name
            if not basename or basename != name or basename in (".", ".."):
                raise ValueError("ZIP entries must be files in the archive root.")
            if item.flag_bits & 0x1:
                raise ValueError("Encrypted ZIP entries are not supported.")
            if item.file_size > 20 * 1024 * 1024:
                raise ValueError("Each ZIP entry must be 20 MB or smaller.")
            total_size += item.file_size
            if total_size > 100 * 1024 * 1024:
                raise ValueError("Uncompressed ZIP contents exceed 100 MB.")
            if basename.casefold() in ("trendpilot_manifest.csv", "manifest.csv"):
                if manifest_data is not None:
                    raise ValueError("The ZIP contains more than one manifest.")
                manifest_data = archive.read(item)
            elif Path(basename).suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                if basename in files:
                    raise ValueError("The ZIP contains duplicate image filenames.")
                image_data = archive.read(item)
                try:
                    with Image.open(io.BytesIO(image_data)) as image:
                        image.verify()
                    with Image.open(io.BytesIO(image_data)) as image:
                        width, height = image.size
                        image_format = (image.format or "").upper()
                except (OSError, UnidentifiedImageError, ValueError) as exc:
                    raise ValueError(f"{basename} is not a valid image.") from exc
                ratio = width / height if height else 0
                if min(width, height) < 320 or not 0.8 <= ratio <= 1.91:
                    raise ValueError(
                        f"{basename} must be at least 320px and use an Instagram feed ratio."
                    )
                allowed_formats = {"JPEG", "PNG", "WEBP"}
                if image_format not in allowed_formats:
                    raise ValueError(f"{basename} is not a supported image format.")
                files[basename] = {
                    "data": image_data,
                    "extension": ".jpg" if image_format == "JPEG" else "." + image_format.lower(),
                }
        if not files:
            raise ValueError("The ZIP contains no supported images.")
        if len(files) > DAILY_IMAGE_LIMIT:
            raise ValueError("A ZIP can contain at most 15 generated images.")

        manifest_rows = []
        if manifest_data is not None:
            try:
                text = manifest_data.decode("utf-8-sig")
                reader = csv.DictReader(io.StringIO(text))
                headers = {str(value or "").strip().lower() for value in (reader.fieldnames or [])}
                if "filename" not in headers:
                    raise ValueError("Manifest must contain a filename column.")
                for source in reader:
                    row = {str(key or "").strip().lower(): str(value or "").strip()
                           for key, value in source.items()}
                    if row.get("status") and row["status"].lower() != "generated":
                        continue
                    filename = Path(row.get("filename", "").replace("\\", "/")).name
                    if not filename or filename not in files:
                        continue
                    manifest_rows.append({**row, "filename": filename})
            except (UnicodeDecodeError, csv.Error) as exc:
                raise ValueError("The ZIP manifest is not a valid UTF-8 CSV.") from exc
        else:
            manifest_rows = [
                {"filename": filename, "id": re.match(r"(?i)^tp-(\d+)-", filename).group(1)
                 if re.match(r"(?i)^tp-(\d+)-", filename) else ""}
                for filename in files
            ]

        by_filename = {row["filename"]: row for row in manifest_rows}
        if len(by_filename) != len(manifest_rows):
            raise ValueError("The manifest maps an image more than once.")
        missing = set(files) - set(by_filename)
        if missing:
            raise ValueError(
                "Every image needs a matching generated manifest row or a tp-{draft-id}- filename."
            )
        if len(manifest_rows) > DAILY_IMAGE_LIMIT:
            raise ValueError("A ZIP can contain at most 15 generated images.")
        return [{**by_filename[name], **files[name]} for name in files]


@app.post("/api/posts/import-zip")
async def import_generated_image_zip(
    file: UploadFile = File(...), user=Depends(require_user)
):
    filename = str(file.filename or "").strip().lower()
    if not filename.endswith(".zip"):
        raise HTTPException(415, "Choose a ZIP archive.")
    payload = await file.read(100 * 1024 * 1024 + 1)
    try:
        images = _read_generated_image_zip(payload)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    current_owner = owner_id(user)
    run_date = None
    reserved_count = 0
    written = []
    try:
        prepared = []
        with connect() as c:
            for image in images:
                raw_id = str(image.get("id") or image.get("post_id") or "").strip()
                post = None
                if raw_id.isdigit():
                    post = c.execute(
                        "SELECT id,topic,caption,hashtags,image_path,status,scheduled_at FROM posts WHERE id=? AND owner_user_id=?",
                        (int(raw_id), current_owner),
                    ).fetchone()
                topic = str(image.get("topic") or image.get("title") or "").strip()
                if post is None and topic:
                    post = c.execute(
                        """SELECT id,topic,caption,hashtags,image_path,status,scheduled_at FROM posts
                           WHERE owner_user_id=? AND lower(trim(topic))=lower(trim(?))
                           ORDER BY id DESC LIMIT 1""",
                        (current_owner, topic),
                    ).fetchone()
                caption = deduplicate_caption_hashtags(
                    str(image.get("caption") or (post["caption"] if post else "")).strip()
                )
                if not topic and post:
                    topic = str(post["topic"] or "").strip()
                if not topic or not caption:
                    raise ValueError(
                        f"{image['filename']} needs a draft ID or topic and caption in the manifest."
                    )
                if post and post["status"] in ("published", "publishing"):
                    raise ValueError(
                        f"Draft #{post['id']} is {post['status']} and cannot be replaced by an import."
                    )
                if post and any(item.get("post_id") == int(post["id"]) for item in prepared):
                    raise ValueError(f"More than one ZIP image maps to draft #{post['id']}.")
                try:
                    raw_tags = json.loads(image.get("hashtags") or "[]")
                    if not isinstance(raw_tags, list):
                        raw_tags = []
                except (TypeError, ValueError):
                    raw_tags = re.findall(r"(?<!\w)#([A-Za-z0-9_]+)", image.get("hashtags", ""))
                if not raw_tags:
                    raw_tags = re.findall(r"(?<!\w)#([A-Za-z0-9_]+)", caption)
                tags = [tag for tag in normalize_hashtags(raw_tags)
                        if tag.casefold() not in hashtags_in_caption(caption)]
                safe_name = f"trendpilot_zip_{uuid.uuid4().hex}{image['extension']}"
                prepared.append({
                    **image,
                    "post_id": int(post["id"]) if post else None,
                    "replaces_valid_image": bool(
                        post and _post_image_is_valid(post["image_path"])
                    ),
                    "topic": topic,
                    "caption": caption,
                    "hashtags": tags,
                    "stored_name": safe_name,
                })

        reserved_count = sum(1 for image in prepared if not image["replaces_valid_image"])
        # Replacing a draft's already-valid image does not consume another daily slot.
        if reserved_count:
            run_date = reserve_daily_image_generation(current_owner, reserved_count)

        for image in prepared:
            path = OUTPUTS / image["stored_name"]
            path.write_bytes(image["data"])
            try:
                media_storage.store_file(path, OUTPUTS)
            except Exception as exc:
                path.unlink(missing_ok=True)
                logger.exception("PostgreSQL imported image persistence failed")
                raise HTTPException(503, "Media storage is temporarily unavailable.") from exc
            written.append(path)

        imported = []
        timestamp = now().isoformat()
        with connect() as c:
            for image in prepared:
                image_path = f"/media/{image['stored_name']}"
                if image["post_id"] is not None:
                    result = c.execute(
                        """UPDATE posts
                           SET topic=?,caption=?,hashtags=?,image_path=?,scheduled_at=NULL,
                               status='pending_approval',error=NULL
                           WHERE id=? AND owner_user_id=?
                             AND status NOT IN ('published','publishing')""",
                        (image["topic"], image["caption"], json.dumps(image["hashtags"]),
                         image_path, image["post_id"], current_owner),
                    )
                    if result.rowcount != 1:
                        raise ValueError(f"Draft #{image['post_id']} changed during import.")
                    post_id = image["post_id"]
                    action = "replaced"
                else:
                    trend = c.execute(
                        "SELECT id,url FROM trends WHERE lower(trim(topic))=lower(trim(?)) LIMIT 1",
                        (image["topic"],),
                    ).fetchone()
                    result = c.execute(
                        """INSERT INTO posts(
                               trend_id,topic,caption,hashtags,image_path,source_url,
                               scheduled_at,status,created_at,owner_user_id
                           ) VALUES(?,?,?,?,?,?,NULL,'pending_approval',?,?) RETURNING id""",
                        (trend["id"] if trend else None, image["topic"], image["caption"],
                         json.dumps(image["hashtags"]), image_path,
                         trend["url"] if trend else None, timestamp, current_owner),
                    )
                    post_id = result.fetchone()["id"]
                    action = "created"
                imported.append({"id": post_id, "topic": image["topic"], "action": action})
        complete_daily_image_generation(
            current_owner, run_date, reserved_count=reserved_count, succeeded=reserved_count
        ) if run_date else None
        return {"ok": True, "imported": len(imported), "posts": imported}
    except (ValueError, RuntimeError) as exc:
        if run_date:
            complete_daily_image_generation(
                current_owner, run_date, reserved_count=reserved_count, succeeded=0
            )
        for path in written:
            try:
                path.unlink()
            except OSError:
                pass
        status_code = 429 if "Daily image limit" in str(exc) else 422
        raise HTTPException(status_code, str(exc)) from exc
    except Exception:
        if run_date:
            complete_daily_image_generation(
                current_owner, run_date, reserved_count=reserved_count, succeeded=0
            )
        for path in written:
            try:
                path.unlink()
            except OSError:
                pass
        raise



# --------------------------------------------------
# TREND REFRESH
# --------------------------------------------------

@app.post("/api/trends/{trend_id}/generate-post")
def generate_post_from_trend(trend_id: int, user=Depends(require_user)):
    """Create one complete, owner-scoped pending draft from a discovered story."""
    current_owner = owner_id(user)
    with connect() as c:
        trend_row = c.execute("SELECT * FROM trends WHERE id=?", (trend_id,)).fetchone()
    if not trend_row:
        raise HTTPException(404, "Trending topic not found. Refresh topics and try again.")
    trend = dict(trend_row)
    if not is_software_it_topic(trend.get("topic") or ""):
        raise HTTPException(422, "This topic is no longer eligible for post generation.")

    with connect() as c:
        prior_post = c.execute(
            "SELECT id,status FROM posts WHERE owner_user_id=? AND trend_id=? ORDER BY id DESC LIMIT 1",
            (current_owner, trend_id),
        ).fetchone()
        if prior_post:
            return {"ok": True, "post_id": prior_post["id"], "status": prior_post["status"], "existing": True}
    if not claim_trend_generation(current_owner, trend_id):
        raise HTTPException(409, "A draft for this topic is already being generated.")

    try:
        article_context = "\n".join(part for part in (
            f"Article summary: {str(trend.get('summary') or '').strip()}" if trend.get("summary") else "",
            f"Original article URL: {str(trend.get('url') or '').strip()}" if trend.get("url") else "",
        ) if part) or str(trend.get("source") or "Trending topic")
        draft = generate_draft_assets(
            trend["topic"], article_context, user_id=current_owner, enforce_limit=True,
        )
        with connect() as c:
            inserted = c.execute(
                """INSERT INTO posts(trend_id,topic,caption,hashtags,image_path,source_url,
                   scheduled_at,status,created_at,owner_user_id)
                   VALUES(?,?,?,?,?,?,NULL,'pending_approval',?,?) RETURNING id""",
                (trend_id, trend["topic"], draft["caption"], json.dumps(draft["hashtags"]),
                 draft["image_path"], trend.get("url") or "", now().isoformat(), current_owner),
            )
            post_id = inserted.fetchone()["id"]
            finish_trend_generation(current_owner, trend_id, post_id=post_id, connection=c)
        log("trend_post_generated", f"Draft #{post_id} created from trend #{trend_id}.", current_owner)
        return {"ok": True, "post_id": post_id, "status": "pending_approval"}
    except Exception as exc:
        safe_error = str(exc)[:1000]
        finish_trend_generation(current_owner, trend_id, error=safe_error)
        log("trend_post_generation_error", f"Trend #{trend_id}: {safe_error}", current_owner)
        raise HTTPException(502, f"Could not complete this draft: {safe_error}") from exc

@app.post("/api/trends/refresh")
def refresh_trends(user=Depends(require_user)):
    try:
        return {"trends": discover_and_store()}

    except Exception as exc:
        raise HTTPException(502, str(exc))


@app.patch("/api/posts/{post_id}")
def edit_post(post_id: int, payload: dict, user=Depends(require_user)):
    current_owner = owner_id(user)
    with connect() as c:
        row = c.execute(
            """
            SELECT status,scheduled_at,caption,hashtags FROM posts
            WHERE id=? AND owner_user_id=?
            """,
            (post_id, current_owner),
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
            WHERE id=? AND owner_user_id=?
              AND status='pending_approval' AND scheduled_at IS NULL
            """,
            (*updates.values(), post_id, current_owner),
        )
        if updated.rowcount != 1:
            raise HTTPException(409, "Draft status changed before the edit was saved.")

    log("post_edited", f"Draft #{post_id} edited.", current_owner)
    return {"ok": True, "status": "pending_approval"}


@app.post("/api/posts/{post_id}/regenerate")
def regenerate_post(post_id: int, user=Depends(require_user)):
    current_owner = owner_id(user)
    with connect() as c:
        row = c.execute(
            """
            SELECT p.*,t.source AS trend_source
            FROM posts p
            LEFT JOIN trends t ON t.id=p.trend_id
            WHERE p.id=? AND p.owner_user_id=?
            """,
            (post_id, current_owner),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Post not found.")
        if row["status"] != "pending_approval" or row["scheduled_at"]:
            raise HTTPException(409, "Only unscheduled pending drafts can be regenerated.")
        existing_images = {
            str(item["image_path"] or "").strip()
            for item in c.execute(
                "SELECT image_path FROM posts WHERE id!=? AND owner_user_id=?",
                (post_id, current_owner),
            ).fetchall()
            if str(item["image_path"] or "").strip()
        }

    try:
        draft = generate_draft_assets(
            row["topic"],
            row["trend_source"] or "Evergreen content idea",
            excluded_images=existing_images,
            exclude_post_id=post_id,
            user_id=current_owner,
            enforce_limit=True,
        )
        with connect() as c:
            updated = c.execute(
                """
                UPDATE posts
                SET caption=?,hashtags=?,image_path=?,error=NULL
                WHERE id=? AND owner_user_id=?
                  AND status='pending_approval' AND scheduled_at IS NULL
                """,
                (
                    draft["caption"],
                    json.dumps(draft["hashtags"]),
                    draft["image_path"],
                    post_id,
                    current_owner,
                ),
            )
            if updated.rowcount != 1:
                raise HTTPException(409, "Draft status changed before regeneration completed.")
        log("post_regenerated", f"Draft #{post_id} regenerated.", current_owner)
        return {"ok": True, "status": "pending_approval"}
    except HTTPException:
        raise
    except Exception as exc:
        with connect() as c:
            c.execute(
                """
                UPDATE posts SET error=?
                WHERE id=? AND owner_user_id=? AND status='pending_approval'
                """,
                (str(exc)[:1000], post_id, current_owner),
            )
        log("post_regenerate_error", f"Draft #{post_id}: {exc}", current_owner)
        raise HTTPException(502, f"Could not regenerate this draft: {exc}")


# --------------------------------------------------
# APPROVE POST
# --------------------------------------------------

@app.post("/api/posts/{post_id}/approve")
def approve_post(post_id: int, user=Depends(require_user)):
    current_owner = owner_id(user)
    active_target = active_account_id(user)
    def scheduled_result(scheduled_at, basis="existing_schedule"):
        return {
            "ok": True,
            "status": "scheduled",
            "scheduled_at": scheduled_at,
            "schedule_basis": basis,
            "message": "Draft approved and scheduled.",
        }

    def approved_pending_result(message):
        return {
            "ok": True,
            "status": "approved",
            "scheduled_at": None,
            "message": f"Approved. Automatic scheduling will retry: {message}",
        }

    def scheduling_error(message):
        with connect() as c:
            row = c.execute(
                """
                SELECT status,scheduled_at FROM posts
                WHERE id=? AND owner_user_id=?
                """,
                (post_id, current_owner),
            ).fetchone()
            if not row:
                raise HTTPException(404, "Post not found.")
            if row and row["scheduled_at"] and row["status"] in ("approved", "scheduled"):
                c.execute(
                    """
                    UPDATE posts SET status='scheduled',approved_at=COALESCE(approved_at,?),error=NULL,explicitly_scheduled=1
                    WHERE id=? AND owner_user_id=?
                      AND status='approved' AND scheduled_at=?
                    """,
                    (now().isoformat(), post_id, current_owner, row["scheduled_at"]),
                )
                return scheduled_result(row["scheduled_at"])
            c.execute(
                """
                UPDATE posts
                SET status='approved',approved_at=COALESCE(approved_at,?),error=?
                WHERE id=? AND owner_user_id=?
                  AND status IN ('pending_approval','approved')
                  AND scheduled_at IS NULL
                """,
                (now().isoformat(), message, post_id, current_owner),
            )
        log("post_approval_schedule_error", f"Post #{post_id}: {message}", current_owner)
        return approved_pending_result(message)

    for _ in range(3):
        with connect() as c:
            row = c.execute(
                """
                SELECT p.status,p.scheduled_at,p.topic,p.caption,p.hashtags,
                       t.category
                FROM posts p
                LEFT JOIN trends t ON t.id=p.trend_id
                WHERE p.id=? AND p.owner_user_id=?
                """,
                (post_id, current_owner),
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
                    UPDATE posts SET status='scheduled',approved_at=COALESCE(approved_at,?),error=NULL,explicitly_scheduled=1
                    WHERE id=? AND owner_user_id=?
                      AND status='approved' AND scheduled_at=?
                    """,
                    (now().isoformat(), post_id, current_owner, row["scheduled_at"]),
                )
            return scheduled_result(row["scheduled_at"])

        slots = next_schedule_slots(1, current_owner, post=row)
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
                  AND scheduled_at=? AND owner_user_id=?
                LIMIT 1
                """,
                (post_id, selected, current_owner),
            ).fetchone()
            if overlap:
                continue

            result = c.execute(
                """
                UPDATE posts
                SET status='scheduled',scheduled_at=?,recommended_at=?,approved_at=COALESCE(approved_at,?),rejected_at=NULL,error=NULL,target_account_id=?,explicitly_scheduled=1
                WHERE id=? AND owner_user_id=?
                  AND status IN ('pending_approval','approved')
                  AND scheduled_at IS NULL
                """,
                (selected, selected, now().isoformat(), active_target, post_id, current_owner),
            )
            if result.rowcount == 1:
                break
    else:
        return scheduling_error(
            "Could not reserve an available schedule slot. Please retry approval."
        )

    log("post_approved", f"Post #{post_id}", current_owner)
    log("post_scheduled", f"Post #{post_id} scheduled for {selected}", current_owner)
    basis = (
        "instagram_historical_performance"
        if _schedule_uses_historical_performance(current_owner)
        else "estimated_fallback"
    )
    _invalidate_dashboard_cache(current_owner)
    return scheduled_result(selected, basis)


# --------------------------------------------------
# REJECT POST
# --------------------------------------------------

@app.post("/api/posts/{post_id}/reject")
def reject_post(post_id: int, user=Depends(require_user)):
    current_owner = owner_id(user)
    with connect() as c:
        result = c.execute(
            """
            UPDATE posts
            SET status='rejected',rejected_at=?,scheduled_at=NULL,publish_next_attempt_at=NULL,error=NULL
            WHERE id=? AND owner_user_id=?
              AND status IN ('pending_approval','approved','scheduled','failed')
            """,
            (now().isoformat(), post_id, current_owner)
        )

        if result.rowcount != 1:
            exists = c.execute(
                "SELECT id FROM posts WHERE id=? AND owner_user_id=?",
                (post_id, current_owner)
            ).fetchone()

            if not exists:
                raise HTTPException(404, "Post not found.")

            raise HTTPException(
                409,
                "Post is not pending approval."
            )

    log("post_rejected", f"Post #{post_id}", current_owner)
    _invalidate_dashboard_cache(current_owner)
    return {
        "ok": True,
        "status": "rejected"
    }


# --------------------------------------------------
# EXPLICIT POST SCHEDULING
# --------------------------------------------------

@app.post("/api/posts/{post_id}/reschedule")
def reschedule(post_id: int, payload: dict, user=Depends(require_user)):
    current_owner = owner_id(user)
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
            "SELECT id,status,approved_at,rejected_at FROM posts WHERE id=? AND owner_user_id=?",
            (post_id, current_owner),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Post not found.")
        if row["status"] not in ("approved", "scheduled", "failed"):
            raise HTTPException(
                409,
                "Approve this post before scheduling it.",
            )
        if not row["approved_at"] or row["rejected_at"]:
            raise HTTPException(409, "Only explicitly approved posts can be scheduled.")

        overlap = c.execute(
            """
            SELECT id FROM posts
            WHERE id!=? AND status IN ('approved','scheduled','publishing')
              AND scheduled_at=? AND owner_user_id=?
            LIMIT 1
            """,
            (post_id, selected.isoformat(), current_owner),
        ).fetchone()
        if overlap:
            raise HTTPException(409, "This posting time is already in use.")

        c.execute(
            """
            UPDATE posts
            SET scheduled_at=?, recommended_at=?,
                status='scheduled', explicitly_scheduled=1, error=NULL,
                publish_next_attempt_at=NULL,publishing_started_at=NULL,
                target_account_id=?
            WHERE id=? AND owner_user_id=?
              AND status IN ('approved','scheduled','failed')
            """,
            (selected.isoformat(), selected.isoformat(), active_account_id(user), post_id, current_owner),
        )

    log("post_scheduled", f"Post #{post_id} scheduled for {selected.isoformat()}", current_owner)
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
def publish_now_immediately(post_id: int, user=Depends(require_user)):
    current_owner = owner_id(user)
    with connect() as c:
        row = c.execute(
            "SELECT * FROM posts WHERE id=? AND owner_user_id=?",
            (post_id, current_owner)
        ).fetchone()

        if not row:
            raise HTTPException(404, "Post not found.")

        post_data = dict(row)

        if row["status"] not in ("approved", "scheduled", "failed"):
            raise HTTPException(
                409,
                "Human approval is required before publishing this post."
            )

        if post_data.get("post_type") == "reel" and post_data.get("reel_id"):
            approval = c.execute("SELECT status,linked_post_id,provider FROM reel_suggestions WHERE id=? AND owner_user_id=?",
                                 (post_data["reel_id"], current_owner)).fetchone()
            if not approval or not _reel_provider_is_renderable(approval["provider"]) or approval["status"] not in ("scheduled", "failed") or int(approval["linked_post_id"] or 0) != int(post_id):
                raise HTTPException(409, "This Reel is not approved for publishing.")

        # Resolve the Instagram account to publish to only after validation.
        account = _publish_account_for_row(row, user=user)

        updated = c.execute(
            """
            UPDATE posts
            SET status='publishing',error=NULL,publishing_started_at=?,
                publish_next_attempt_at=NULL,target_account_id=?
            WHERE id=? AND owner_user_id=?
            AND status IN ('approved','scheduled','failed')
            AND approved_at IS NOT NULL AND rejected_at IS NULL
            AND (instagram_id IS NULL OR TRIM(instagram_id)='')
            """,
            (now().isoformat(), str(account.get("user_id") or current_owner), post_id, current_owner)
        )

        if updated.rowcount != 1:
            raise HTTPException(
                409,
                "Post is already being processed."
            )
        if post_data.get("post_type") == "reel" and post_data.get("reel_id"):
            claimed_reel = c.execute(
                "UPDATE reel_suggestions SET status='publishing',error=NULL,updated_at=? WHERE id=? AND owner_user_id=? AND linked_post_id=? AND status IN ('scheduled','failed') AND provider IN ('verified_free_ai_video','local_flux_ffmpeg_motion')",
                (now().isoformat(), post_data["reel_id"], current_owner, post_id),
            )
            if claimed_reel.rowcount != 1:
                c.execute("UPDATE posts SET status='failed',publishing_started_at=NULL,error='Reel approval is no longer active.' WHERE id=? AND owner_user_id=? AND status='publishing'",
                          (post_id, current_owner))
                raise HTTPException(409, "This Reel is not approved for publishing.")

    try:
        stored_image_path = str(row["image_path"] or "").strip()
        if post_data.get("post_type") == "reel" and post_data.get("reel_id"):
            with connect() as c:
                approval = c.execute("SELECT status,linked_post_id,provider FROM reel_suggestions WHERE id=? AND owner_user_id=?",
                                     (post_data["reel_id"], current_owner)).fetchone()
            if not approval or not _reel_provider_is_renderable(approval["provider"]) or approval["status"] != "publishing" or int(approval["linked_post_id"] or 0) != int(post_id):
                raise RuntimeError("Reel approval is no longer active; publishing was stopped.")
            final_path = Path(stored_image_path)
            if not final_path.is_file() and stored_image_path:
                try:
                    media_storage.ensure_local(final_path, OUTPUTS)
                except Exception:
                    logger.exception("Could not pre-restore Reel #%s MP4 before publishing", post_data["reel_id"])
            image_url = signed_reel_url(current_owner, int(post_data["reel_id"]))
        elif stored_image_path.startswith("https://"):
            image_url = stored_image_path
        else:
            image_url = instagram_media_url(
                current_owner,
                Path(stored_image_path).name,
            )
        result = publish_post(
            post_data,
            access_token=account["access_token"],
            ig_user_id=account["ig_user_id"],
            image_url=image_url,
        )
        instagram_id = str((result or {}).get("instagram_id") or "").strip()
        if not instagram_id:
            raise RuntimeError("Instagram returned no published media ID.")
    except Exception as exc:
        with connect() as c:
            c.execute(
                """
                UPDATE posts
                SET status='failed',error=?,publishing_started_at=NULL,
                    publish_attempts=COALESCE(publish_attempts,0)+1,
                    publish_next_attempt_at=NULL
                WHERE id=? AND owner_user_id=? AND status='publishing'
                """,
                (str(exc)[:1000], post_id, current_owner)
            )
            if post_data.get("post_type") == "reel" and post_data.get("reel_id"):
                c.execute(
                    "UPDATE reel_suggestions SET status='failed',error=?,updated_at=? WHERE id=? AND owner_user_id=?",
                    (str(exc)[:1000], now().isoformat(), post_data["reel_id"], current_owner),
                )

        _log_publishing_event(
            "publish_error",
            f"Post #{post_id}: {exc}",
            current_owner,
        )
        raise HTTPException(
            502,
            f"Instagram publishing failed: {exc}"
        )

    published_at = now().isoformat()
    try:
        with connect() as c:
            saved = c.execute(
                """
                UPDATE posts
                SET status='published',
                    instagram_id=?,
                    published_at=?,
                    error=NULL,
                    publish_attempts=0,
                    publish_next_attempt_at=NULL,
                    publishing_started_at=NULL
                WHERE id=? AND owner_user_id=? AND status='publishing'
                """,
                (
                    instagram_id,
                    published_at,
                    post_id,
                    current_owner,
                )
            )
            if post_data.get("post_type") == "reel" and post_data.get("reel_id"):
                c.execute(
                    "UPDATE reel_suggestions SET status='published',instagram_id=?,updated_at=? WHERE id=? AND owner_user_id=?",
                    (instagram_id, published_at, post_data["reel_id"], current_owner),
                )
        if saved.rowcount != 1:
            raise RuntimeError("Published Instagram media ID was not saved to the post.")
    except Exception as exc:
        _log_publishing_event(
            "published_status_save_error",
            f"Meta confirmed post #{post_id} as {instagram_id}, but TrendPilot could not verify the saved status: {exc}",
            current_owner,
        )
        raise HTTPException(
            503,
            "Instagram confirmed publishing, but TrendPilot could not verify the saved post status. Check publishing history before trying again."
        ) from exc

    _log_publishing_event(
            "post_published_now",
            f"Instagram post #{post_id}",
            current_owner,
    )
    _invalidate_dashboard_cache(current_owner)
    return {
        "ok": True,
        "status": "published",
        "instagram_id": instagram_id,
        "published_at": published_at,
        "message": "Instagram post published successfully."
    }


# --------------------------------------------------
# RUN SERVER
# --------------------------------------------------

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app:app",
        host="0.0.0.0" if os.getenv("RENDER", "").lower() == "true" else "127.0.0.1",
        port=int(os.getenv("PORT", "8502")),
        reload=False
    )
