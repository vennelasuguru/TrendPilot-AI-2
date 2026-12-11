
from __future__ import annotations

import os
import json
import io
import hashlib
import logging
import math
import random
import re
import time
import errno
import sqlite3
import threading
import uuid
import requests
import hmac
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from dotenv import load_dotenv
from apscheduler.schedulers.background import BackgroundScheduler
from PIL import Image, ImageOps, UnidentifiedImageError
from post_utils import (
    deduplicate_caption_hashtags,
    hashtags_in_caption,
    normalize_hashtags,
)
from recommendation import analyze_performance, prompt_context, rank_trends, topic_key
import authentication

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

from trends import (
    discover_trends,
    display_title,
    diversify_topics,
    filter_software_it_topics,
)
from content import generate_post
from imagegen import (
    create_ai_post_image,
    create_post_image,
    persist_image,
    search_unsplash_photo,
)
from publisher import publish_post, publishing_status


# --------------------------------------------------
# APP CONFIGURATION
# --------------------------------------------------

app = FastAPI(title="TrendPilot AI 2.0")
logger = logging.getLogger(__name__)
scheduler = BackgroundScheduler(timezone=TZ)

_thread_lock = threading.Lock()
_process_lock_fd = None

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

DAILY_TARGET = max(15, int(os.getenv("DAILY_POST_TARGET", "15")))
SUGGESTED_POST_TARGET = max(1, int(os.getenv("SUGGESTED_POST_TARGET", "5")))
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
        ensure_column("posts", "owner_user_id", "TEXT")
        ensure_column("posts", "suggestion_id", "INTEGER")
        ensure_column("posts", "publish_attempts", "INTEGER NOT NULL DEFAULT 0")
        ensure_column("posts", "publish_next_attempt_at", "TEXT")
        ensure_column("posts", "publishing_started_at", "TEXT")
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
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_posts_owner_schedule ON posts(owner_user_id,status,scheduled_at)"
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


def require_user(request: Request):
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


def _instagram_profile_for_token(token):
    fields = "id,username,name,profile_picture_url,followers_count,media_count"
    try:
        profile = _graph_request("me", {"fields": fields}, token)
    except RuntimeError:
        profile = {}
    if profile.get("id") and profile.get("username"):
        return profile

    pages = _graph_request(
        "me/accounts",
        {
            "fields": (
                "id,name,instagram_business_account"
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
    profiles = [
        page.get("instagram_business_account")
        for page in page_data
        if page.get("instagram_business_account", {}).get("id")
        and page.get("instagram_business_account", {}).get("username")
    ]
    if len(profiles) != 1:
        raise RuntimeError(
            "Meta must return exactly one connected professional Instagram account. "
            "Check the account and Login for Business permissions."
        )
    return profiles[0]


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
        encrypted_token = authentication.encrypt_token(token)
        token_expires_at = _token_expiration(token_payload)
        user_id = None
        timestamp = authentication.utc_iso()
        with connect() as c:
            existing = c.execute(
                "SELECT user_id FROM instagram_accounts WHERE ig_user_id=?",
                (str(profile["id"]),),
            ).fetchone()
            if existing:
                user_id = existing["user_id"]
                c.execute(
                    """
                    UPDATE instagram_accounts
                    SET username=?,profile_picture_url=?,followers_count=?,media_count=?,
                        access_token_ciphertext=?,token_expires_at=?,updated_at=?
                    WHERE user_id=?
                    """,
                    (
                        str(profile["username"]),
                        profile.get("profile_picture_url"),
                        profile.get("followers_count"),
                        profile.get("media_count"),
                        encrypted_token,
                        token_expires_at,
                        timestamp,
                        user_id,
                    ),
                )
            else:
                user_id = uuid.uuid4().hex
                c.execute(
                    "INSERT INTO users(id,created_at) VALUES(?,?)",
                    (user_id, timestamp),
                )
                c.execute(
                    """
                    INSERT INTO instagram_accounts(
                        user_id,ig_user_id,username,profile_picture_url,
                        followers_count,media_count,access_token_ciphertext,
                        token_expires_at,created_at,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        user_id,
                        str(profile["id"]),
                        str(profile["username"]),
                        profile.get("profile_picture_url"),
                        profile.get("followers_count"),
                        profile.get("media_count"),
                        encrypted_token,
                        token_expires_at,
                        timestamp,
                        timestamp,
                    ),
                )

            configured_ig_id = os.getenv("IG_USER_ID", "").strip()
            if configured_ig_id and configured_ig_id == str(profile["id"]):
                c.execute(
                    "UPDATE posts SET owner_user_id=? WHERE owner_user_id IS NULL",
                    (user_id,),
                )
                c.execute(
                    "UPDATE activity SET owner_user_id=? WHERE owner_user_id IS NULL",
                    (user_id,),
                )
            authentication.revoke_session(
                c, request.cookies.get(authentication.SESSION_COOKIE)
            )
            raw_session, _, _ = authentication.create_session(c, user_id)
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
    account = account_for_owner(owner_id(user))
    if account.get("token_expires_at") and account["token_expires_at"] <= authentication.utc_iso():
        return {
            "authenticated": False,
            "reason": "Instagram authorization expired. Continue with Instagram to reconnect.",
        }
    return {
        "authenticated": True,
        "account": {
            "username": account["username"],
            "profile_picture_url": account["profile_picture_url"],
            "followers_count": account["followers_count"],
            "media_count": account["media_count"],
        },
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

def discover_and_store():
    found = discover_trends()

    if not isinstance(found, list):
        raise RuntimeError("Trend discovery returned invalid data.")
    found = filter_software_it_topics(found)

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
                    discovered_at=excluded.discovered_at,
                    category=COALESCE(excluded.category,category),
                    hashtags=COALESCE(excluded.hashtags,hashtags)
                """,
                (
                    topic,
                    t.get("source", ""),
                    t.get("url", ""),
                    t.get("popularity", t.get("score")),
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
                    t.get("popularity", t.get("score")),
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
            "SELECT status,run_token,updated_at FROM daily_generation_runs WHERE run_date=?",
            (run_key,),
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
                token, timestamp, timestamp, run_key,
                existing["run_token"], existing["updated_at"],
            ),
        )
        return token if claimed.rowcount == 1 else None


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


def generate_draft_assets(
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

    photo = search_unsplash_photo(
        suggested_topic,
        _used_unsplash_photo_ids(user_id),
    )
    if not _post_image_is_valid(photo.get("image_url")):
        raise RuntimeError("Unsplash did not return a usable HTTPS photo.")
    required_attribution = (
        "photo_id",
        "photographer_name",
        "photographer_url",
        "source_url",
    )
    if any(not str(photo.get(key) or "").strip() for key in required_attribution):
        raise RuntimeError("Unsplash returned incomplete photo attribution.")

    included = hashtags_in_caption(caption)
    hashtags = [tag for tag in hashtags if tag.casefold() not in included]
    return {
        "suggested_topic": suggested_topic,
        "caption": caption,
        "hashtags": hashtags,
        "image_path": photo["image_url"],
        "image_source_id": photo["photo_id"],
        "photographer_name": photo["photographer_name"],
        "photographer_url": photo["photographer_url"],
        "image_source_url": photo["source_url"],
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
    horizon = max(365, max_existing_offset + count * 2 + 30)
    chooser = random.SystemRandom()
    while len(slots) < count and day_offset < horizon:
        day = (current + timedelta(days=day_offset)).date()
        daily_target = 4 if day_offset == 0 else 3
        occupancy = daily_counts.get(day, 0)
        while len(slots) < count and occupancy < daily_target:
            candidates = []
            for minute_of_day in _candidate_slot_times(day, performance):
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
    with connect() as c:
        owners = [
            row["user_id"]
            for row in c.execute(
                "SELECT user_id FROM instagram_accounts ORDER BY created_at"
            ).fetchall()
        ]
    for user_id in owners:
        run_date = now().date().isoformat()
        _autopilot_for_user(user_id)
        if _daily_generation_completed(run_date, user_id):
            _generate_suggestions_for_user(user_id)
        else:
            log(
                "suggestion_generation_skipped",
                f"Daily post generation for {run_date} is not complete.",
                user_id,
            )


def _autopilot_for_user(user_id):
    if not acquire_process_lock():
        log("autopilot", "Another process is already running.")
        return

    run_date = now().date().isoformat()
    run_token = None
    created = 0
    failed = 0
    attempts = 0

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
            update_daily_generation_run(run_date, user_id, run_token, "complete", 0)
            log("autopilot", "Daily generation target already met.", user_id)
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
            update_daily_generation_run(run_date, user_id, run_token, "running", created)

            try:
                topic = str(trend["topic"]).strip()
                draft = generate_draft_assets(
                    topic,
                    trend.get("source", ""),
                    excluded_images=existing_images,
                    user_id=user_id,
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
                            generation_attempt,
                            owner_user_id
                        )
                        VALUES(?,?,?,?,?, ?,NULL,?,?,NULL,?,?)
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

                update_daily_generation_run(run_date, user_id, run_token, "running", created)

                log(
                    "autopilot_post_created",
                    f"Post {created}/{needed}: {topic}",
                    user_id,
                )

            except Exception as exc:
                failed += 1

                log(
                    "autopilot_post_error",
                    f"Attempt {attempts}/{MAX_GENERATION_ATTEMPTS}: {exc}",
                    user_id,
                )

        complete = existing + created >= DAILY_TARGET
        run_status = "complete" if complete else "incomplete"
        update_daily_generation_run(
            run_date, user_id,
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
            ),
            user_id,
        )

        if not complete:
            log(
                "daily_target_incomplete",
                f"Generated {existing + created}/{DAILY_TARGET} drafts. A later recovery run can retry.",
                user_id,
            )

    except Exception as exc:
        if run_token:
            try:
                update_daily_generation_run(run_date, user_id, run_token, "failed", created, exc)
            except Exception as update_error:
                log("daily_run_state_error", str(update_error), user_id)
        log("autopilot_error", str(exc), user_id)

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
    stale_before = (current - timedelta(minutes=5)).isoformat()

    with connect() as c:
        c.execute(
            """
            UPDATE posts
            SET status='failed',
                publishing_started_at=NULL,
                publish_next_attempt_at=NULL,
                error=COALESCE(
                    error,
                    'Publishing was interrupted. Automatic retry stopped; use Post Now to publish manually.'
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
            """
            UPDATE posts
            SET status='failed',
                publish_next_attempt_at=NULL,
                error=COALESCE(
                    error,
                    'A previous publishing attempt failed. Automatic retry stopped; use Post Now to publish manually.'
                )
            WHERE status='scheduled'
              AND publish_next_attempt_at IS NOT NULL
              AND owner_user_id IS NOT NULL
              AND (instagram_id IS NULL OR TRIM(instagram_id)='')
            """
        )
        rows = c.execute(
            """
            SELECT *
            FROM posts
            WHERE status IN ('approved','scheduled')
              AND scheduled_at IS NOT NULL
              AND owner_user_id IS NOT NULL
              AND (instagram_id IS NULL OR TRIM(instagram_id)='')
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
                    SET status='publishing',error=NULL,publishing_started_at=?,
                        publish_next_attempt_at=NULL
                    WHERE id=? AND owner_user_id=?
                      AND status IN ('approved','scheduled')
                      AND (instagram_id IS NULL OR TRIM(instagram_id)='')
                    """,
                    (
                        current.isoformat(),
                        row["id"],
                        row["owner_user_id"],
                    )
                )

                if updated.rowcount != 1:
                    continue

            try:
                account = account_for_owner(row["owner_user_id"], with_token=True)
                result = publish_post(
                    dict(row),
                    access_token=account["access_token"],
                    ig_user_id=account["ig_user_id"],
                    image_url=signed_media_url(
                        row["owner_user_id"],
                        Path(row["image_path"]).name,
                    ),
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

                _log_publishing_event(
                    "scheduled_published",
                    f"Instagram post #{row['id']}",
                    row["owner_user_id"],
                )

            except Exception as exc:
                with connect() as c:
                    c.execute(
                        """
                        UPDATE posts
                        SET status='failed',
                            error=?,
                            publish_attempts=COALESCE(publish_attempts,0)+1,
                            publish_next_attempt_at=NULL,
                            publishing_started_at=NULL
                        WHERE id=? AND owner_user_id=? AND status='publishing'
                        """,
                        (
                            str(exc)[:1000],
                            row["id"],
                            row["owner_user_id"],
                        )
                    )

                _log_publishing_event(
                    "publish_error",
                    f"Post #{row['id']}: {exc}",
                    row["owner_user_id"],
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
            coalesce=True,
            next_run_time=now(),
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
    if SCHEDULER_ENABLED and now() >= scheduled_time:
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


def instagram_image_bytes(path):
    try:
        with Image.open(path) as source:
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
    try:
        user = require_user(request)
        authorized = _owner_has_media(user["user_id"], filename)
    except HTTPException:
        owner = request.query_params.get("owner", "")
        expires = request.query_params.get("expires", "")
        signature = request.query_params.get("signature", "")
        if owner and authentication.valid_media_signature(
            owner, filename, expires, signature
        ):
            authorized = _owner_has_media(owner, filename)
    if not authorized:
        raise HTTPException(404)

    path = (OUTPUTS / filename).resolve()

    if path.parent != OUTPUTS.resolve() or not path.is_file():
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
def dashboard(user=Depends(require_user)):
    current_owner = owner_id(user)
    with connect() as c:
        posts = c.execute(
            """
            SELECT *
            FROM posts
            WHERE owner_user_id=?
            ORDER BY created_at DESC
            LIMIT 100
            """,
            (current_owner,),
        ).fetchall()
        post_count_rows = c.execute(
            """
            SELECT status,scheduled_at,image_path
            FROM posts
            WHERE owner_user_id=?
            """,
            (current_owner,),
        ).fetchall()

        trends = diversify_topics(filter_software_it_topics(c.execute(
            """
            SELECT *
            FROM trends
            ORDER BY discovered_at DESC,id DESC
            LIMIT 300
            """
        ).fetchall()), limit=30)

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
            """
            SELECT image_path
            FROM posts
            WHERE substr(created_at,1,10)=?
              AND owner_user_id=?
              AND caption IS NOT NULL
              AND TRIM(caption)!=''
            """,
            (now().date().isoformat(), current_owner)
        ).fetchall()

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
            (f"{now().date().isoformat()}:{current_owner}",),
        ).fetchone()

    valid_posts = [row for row in posts if _post_image_is_valid(row["image_path"])]
    valid_count_rows = [
        row for row in post_count_rows
        if _post_image_is_valid(row["image_path"])
    ]
    status_counts = {}
    for row in valid_count_rows:
        status = row["status"]
        status_counts[status] = status_counts.get(status, 0) + 1
    counts = dict(status_counts)
    counts["total"] = len(valid_count_rows)
    counts["scheduled"] = sum(
        1 for row in valid_count_rows
        if row["status"] in ("approved", "scheduled") and row["scheduled_at"]
    )
    counts["approved"] = status_counts.get("approved", 0)
    counts["published"] = status_counts.get("published", 0)
    counts["rejected"] = status_counts.get("rejected", 0)
    daily_count = sum(
        1 for row in daily_rows if _post_image_is_valid(row["image_path"])
    )

    return {
        "posts": [post_json(r) for r in valid_posts[:100]],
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
        "daily_run": dict(daily_run) if daily_run else None,
        "trend_last_refresh": trend_refresh_at,
        "trend_discovery_status": (
            "active" if trend_refresh_at else "starting"
        )
    }


@app.get("/api/calendar/posts")
def calendar_posts(start: str, end: str, user=Depends(require_user)):
    current_owner = owner_id(user)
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
              AND owner_user_id=?
            ORDER BY scheduled_at ASC, id ASC
            """,
            (current_owner,),
        ).fetchall()

    posts = []
    for row in rows:
        if not _post_image_is_valid(row["image_path"]):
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
        account = account_for_owner(user_id, with_token=True)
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
    account = account_for_owner(current_owner, with_token=True)
    cached, _, cache_is_fresh = _read_insights_cache(current_owner, requested_days)
    if cached and cached.get("metric_definition_version") != 2:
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

    enriched_posts, media_cache_fresh = _read_media_snapshot_cache(current_owner)
    media_snapshot_stale = enriched_posts is not None and (not media_cache_fresh or refresh)
    media_error = None
    if enriched_posts is None or refresh or not media_cache_fresh:
        media_fields = (
            "id,caption,media_type,media_url,thumbnail_url,permalink,timestamp,"
            "like_count,comments_count,children{media_url,thumbnail_url,media_type}"
        )
        media_data, media_error = _graph_get(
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
            _write_media_snapshot_cache(current_owner, enriched_posts)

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
        current_owner,
        _performance_records(enriched_posts[:30]),
    )

    payload = {
        "metric_definition_version": 2,
        "connected": not account_error,
        "reason": account_error,
        "account": account_data,
        "metrics": account_metrics,
        "published_posts": [
            post for post in enriched_posts
            if post.get("image_url")
        ][:30],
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
    _write_insights_cache(current_owner, requested_days, payload)
    return payload


@app.get("/api/instagram/posts/{post_id}")
def instagram_post_insights(post_id: int, user=Depends(require_user)):
    current_owner = owner_id(user)
    account = account_for_owner(current_owner, with_token=True)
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


@app.delete("/api/posts/{post_id}/instagram")
def delete_instagram_post(post_id: int, user=Depends(require_user)):
    """Delete a successfully published post from Instagram before removing it locally."""
    current_owner = owner_id(user)
    account = account_for_owner(current_owner, with_token=True)
    with connect() as c:
        row = c.execute(
            """
            SELECT instagram_id FROM posts
            WHERE id=? AND owner_user_id=? AND status='published'
              AND instagram_id IS NOT NULL AND TRIM(instagram_id)!=''
            """,
            (post_id, current_owner),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Published Instagram post not found.")

    media_id = str(row["instagram_id"]).strip()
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
        granted = {
            item.get("permission") for item in permissions.get("data", [])
            if item.get("status") == "granted"
        }
        missing_permissions = {"instagram_basic", "instagram_manage_contents"} - granted
        if missing_permissions:
            raise HTTPException(
                403,
                "Instagram deletion requires instagram_basic and instagram_manage_contents permissions. "
                "Update the Meta Login for Business configuration and reconnect.",
            )
        response = requests.delete(
            f"https://graph.facebook.com/{version}/{media_id}",
            params={"access_token": account["access_token"]},
            timeout=30,
        )
        payload = response.json()
    except HTTPException:
        raise
    except (requests.RequestException, ValueError) as exc:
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
        raise HTTPException(status_code, detail)

    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise HTTPException(502, "Instagram did not confirm deletion; the post remains in TrendPilot.")

    with connect() as c:
        deleted = c.execute(
            "DELETE FROM posts WHERE id=? AND owner_user_id=? AND status='published' AND instagram_id=?",
            (post_id, current_owner, media_id),
        )
        if deleted.rowcount != 1:
            raise HTTPException(409, "Instagram deleted the post, but its local record changed. Refresh the dashboard.")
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

    if run and run["status"] in ("failed", "incomplete") and run["error"] == STALE_SUGGESTION_ERROR:
        _start_suggestion_generation(current_owner)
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
    if post["status"] == "pending_approval":
        with connect() as c:
            updated = c.execute(
                """
                UPDATE posts SET status='approved',error=NULL
                WHERE id=? AND owner_user_id=? AND status='pending_approval'
                """,
                (post["id"], current_owner),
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

def generate_extra_post_worker(user_id):
    if not acquire_process_lock():
        log("extra_post", "Another generation process is running.")
        return
    try:
        discover_and_store()
        with connect() as c:
            trends = diversify_topics(filter_software_it_topics(c.execute("""
                SELECT *
                FROM trends
                ORDER BY discovered_at DESC,id DESC
                LIMIT 300
            """).fetchall()), limit=100)
            existing_rows = c.execute(
                "SELECT topic,image_path FROM posts WHERE owner_user_id=?",
                (user_id,),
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
                    user_id=user_id,
                )
                with connect() as c:
                    c.execute(
                        """
                        INSERT INTO posts(
                            trend_id, topic, caption, hashtags,
                            image_path, source_url, scheduled_at, status, created_at,
                            owner_user_id
                        )
                        VALUES(?,?,?,?,?,?,NULL,?,?,?)
                        """,
                        (
                            trend["id"],
                            topic,
                            draft["caption"],
                            json.dumps(draft["hashtags"]),
                            draft["image_path"],
                            trend["url"],
                            "pending_approval",
                            now().isoformat(),
                            user_id,
                        )
                    )
                if trend["id"]:
                    with connect() as c:
                        c.execute(
                            "UPDATE trends SET processed=1 WHERE id=?",
                            (trend["id"],)
                        )
                log("extra_post_created", topic, user_id)
                return
            except Exception as exc:
                last_error = exc
                log("extra_post_attempt_error", str(exc), user_id)
        raise RuntimeError(
            f"Could not generate one extra post: {last_error}"
        )
    except Exception as exc:
        log("extra_post_error", str(exc), user_id)
    finally:
        release_process_lock()
@app.post("/api/posts/generate-extra")
def generate_extra_post(user=Depends(require_user)):
    current_owner = owner_id(user)
    threading.Thread(
        target=generate_extra_post_worker,
        args=(current_owner,),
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
    def scheduled_result(scheduled_at, basis="existing_schedule"):
        return {
            "ok": True,
            "status": "scheduled",
            "scheduled_at": scheduled_at,
            "schedule_basis": basis,
            "message": "Draft approved and scheduled.",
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
                    UPDATE posts SET status='scheduled',error=NULL
                    WHERE id=? AND owner_user_id=?
                      AND status='approved' AND scheduled_at=?
                    """,
                    (post_id, current_owner, row["scheduled_at"]),
                )
                return scheduled_result(row["scheduled_at"])
            c.execute(
                """
                UPDATE posts
                SET error=?
                WHERE id=? AND owner_user_id=?
                  AND status IN ('pending_approval','approved')
                  AND scheduled_at IS NULL
                """,
                (message, post_id, current_owner),
            )
        log("post_approval_schedule_error", f"Post #{post_id}: {message}", current_owner)
        raise HTTPException(503, message)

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
                    UPDATE posts SET status='scheduled',error=NULL
                    WHERE id=? AND owner_user_id=?
                      AND status='approved' AND scheduled_at=?
                    """,
                    (post_id, current_owner, row["scheduled_at"]),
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
                SET status='scheduled',scheduled_at=?,recommended_at=?,error=NULL
                WHERE id=? AND owner_user_id=?
                  AND status IN ('pending_approval','approved')
                  AND scheduled_at IS NULL
                """,
                (selected, selected, post_id, current_owner),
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
            SET status='rejected',error=NULL
            WHERE id=? AND owner_user_id=?
              AND status IN ('pending_approval','approved','scheduled','failed')
            """,
            (post_id, current_owner)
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
            "SELECT id,status FROM posts WHERE id=? AND owner_user_id=?",
            (post_id, current_owner),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Post not found.")
        if row["status"] not in ("approved", "scheduled", "failed"):
            raise HTTPException(
                409,
                "Approve this post before scheduling it.",
            )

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
                status='scheduled', error=NULL,
                publish_next_attempt_at=NULL,publishing_started_at=NULL
            WHERE id=? AND owner_user_id=?
              AND status IN ('approved','scheduled','failed')
            """,
            (selected.isoformat(), selected.isoformat(), post_id, current_owner),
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
    account = account_for_owner(current_owner, with_token=True)
    with connect() as c:
        row = c.execute(
            "SELECT * FROM posts WHERE id=? AND owner_user_id=?",
            (post_id, current_owner)
        ).fetchone()

        if not row:
            raise HTTPException(404, "Post not found.")

        if row["status"] not in ("approved", "scheduled", "failed"):
            raise HTTPException(
                409,
                "Human approval is required before publishing this post."
            )

        updated = c.execute(
            """
            UPDATE posts
            SET status='publishing',error=NULL,publishing_started_at=?,
                publish_next_attempt_at=NULL
            WHERE id=? AND owner_user_id=?
            AND status IN ('approved','scheduled','failed')
            """,
            (now().isoformat(), post_id, current_owner)
        )

        if updated.rowcount != 1:
            raise HTTPException(
                409,
                "Post is already being processed."
            )

    try:
        stored_image_path = str(row["image_path"] or "").strip()
        if stored_image_path.startswith("https://"):
            image_url = stored_image_path
        else:
            image_url = signed_media_url(
                current_owner,
                Path(stored_image_path).name,
            )
        result = publish_post(
            dict(row),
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
        host="127.0.0.1",
        port=int(os.getenv("PORT", "8502")),
        reload=False
    )
