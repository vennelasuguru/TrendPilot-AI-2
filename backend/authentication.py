import base64
import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit

from cryptography.fernet import Fernet, InvalidToken


SESSION_COOKIE = "trendpilot_session"
OAUTH_NONCE_COOKIE = "trendpilot_oauth_nonce"
SESSION_TTL = timedelta(days=14)
OAUTH_STATE_TTL = timedelta(minutes=10)
MEDIA_SIGNATURE_TTL = timedelta(hours=1)


def utc_now():
    return datetime.now(timezone.utc)


def utc_iso(value=None):
    return (value or utc_now()).isoformat()


def _fernet():
    key = os.getenv("TOKEN_ENCRYPTION_KEY", "").strip()
    if not key:
        raise RuntimeError("TOKEN_ENCRYPTION_KEY must be configured before Instagram OAuth.")
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise RuntimeError("TOKEN_ENCRYPTION_KEY must be a valid Fernet key.") from exc


def validate_encryption_key():
    _fernet()


def encrypt_token(token):
    return _fernet().encrypt(token.encode("utf-8")).decode("ascii")


def decrypt_token(token_ciphertext):
    try:
        return _fernet().decrypt(token_ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeEncodeError) as exc:
        raise RuntimeError("Could not decrypt the stored Instagram token; check TOKEN_ENCRYPTION_KEY.") from exc


def new_oauth_state(connection):
    connection.execute(
        "DELETE FROM oauth_states WHERE expires_at<=?",
        (utc_iso(),),
    )
    state = secrets.token_urlsafe(32)
    browser_nonce = secrets.token_urlsafe(32)
    connection.execute(
        "INSERT INTO oauth_states(state_hash,browser_nonce_hash,expires_at) VALUES(?,?,?)",
        (hashlib.sha256(state.encode("ascii")).hexdigest(),
         hashlib.sha256(browser_nonce.encode("ascii")).hexdigest(),
         utc_iso(utc_now() + OAUTH_STATE_TTL)),
    )
    return state, browser_nonce


def consume_oauth_state_with_reason(connection, state, browser_nonce):
    if not state:
        return False, "missing_state"
    if not browser_nonce:
        return False, "missing_nonce_cookie"
    if len(state) > 512 or len(browser_nonce) > 256:
        return False, "invalid_value_length"
    state_hash = hashlib.sha256(state.encode("utf-8")).hexdigest()
    browser_nonce_hash = hashlib.sha256(browser_nonce.encode("utf-8")).hexdigest()
    existing = connection.execute(
        "SELECT browser_nonce_hash,expires_at FROM oauth_states WHERE state_hash=?",
        (state_hash,),
    ).fetchone()
    if not existing:
        return False, "state_not_found_or_already_used"
    if existing["expires_at"] <= utc_iso():
        return False, "state_expired"
    if not hmac.compare_digest(existing["browser_nonce_hash"], browser_nonce_hash):
        return False, "nonce_mismatch"

    consumed = connection.execute(
        """
        DELETE FROM oauth_states
        WHERE state_hash=? AND browser_nonce_hash=? AND expires_at>?
        RETURNING state_hash
        """,
        (state_hash, browser_nonce_hash, utc_iso()),
    ).fetchone()
    if not consumed:
        return False, "state_expired_or_already_used"
    if not hmac.compare_digest(consumed["state_hash"], state_hash):
        return False, "state_hash_mismatch"
    return True, "validated"


def consume_oauth_state(connection, state, browser_nonce):
    valid, _ = consume_oauth_state_with_reason(connection, state, browser_nonce)
    return valid


def create_session(connection, user_id, active_account_id=None):
    raw_session = secrets.token_urlsafe(48)
    csrf_token = secrets.token_urlsafe(32)
    expires_at = utc_iso(utc_now() + SESSION_TTL)
    connection.execute(
        """
        INSERT INTO auth_sessions(
            session_hash,user_id,csrf_token,created_at,expires_at,active_account_id
        )
        VALUES(?,?,?,?,?,?)
        """,
        (hashlib.sha256(raw_session.encode("ascii")).hexdigest(),
         user_id, csrf_token, utc_iso(), expires_at, active_account_id),
    )
    return raw_session, csrf_token, expires_at


def update_session(connection, raw_session, user_id=None, active_account_id=None):
    """Switch a live session's Meta workspace or active Instagram account."""
    if not raw_session:
        return False
    session_hash = hashlib.sha256(raw_session.encode("utf-8")).hexdigest()
    assignments = []
    parameters = []
    if user_id is not None:
        assignments.append("user_id=?")
        parameters.append(user_id)
    if active_account_id is not None:
        assignments.append("active_account_id=?")
        parameters.append(active_account_id)
    if not assignments:
        return False
    parameters.append(session_hash)
    updated = connection.execute(
        f"UPDATE auth_sessions SET {', '.join(assignments)} WHERE session_hash=?",
        tuple(parameters),
    )
    return updated.rowcount == 1


def find_session(connection, raw_session):
    if not raw_session or len(raw_session) > 256:
        return None
    session_hash = hashlib.sha256(raw_session.encode("utf-8")).hexdigest()
    row = connection.execute(
        """
        SELECT COALESCE(a.meta_authorization_id, s.user_id) AS user_id,
               s.csrf_token, s.expires_at,
               COALESCE(s.active_account_id, s.user_id) AS active_account_id,
               a.ig_user_id, a.username, a.profile_picture_url,
               a.followers_count, a.media_count
        FROM auth_sessions s
        LEFT JOIN instagram_accounts a
          ON a.user_id = COALESCE(s.active_account_id, s.user_id)
        WHERE s.session_hash=?
        """,
        (session_hash,),
    ).fetchone()
    if not row or row["expires_at"] <= utc_iso():
        if row:
            connection.execute(
                "DELETE FROM auth_sessions WHERE session_hash=?",
                (session_hash,),
            )
        return None
    return dict(row)


def revoke_session(connection, raw_session):
    if raw_session:
        session_hash = hashlib.sha256(raw_session.encode("utf-8")).hexdigest()
        connection.execute(
            "DELETE FROM auth_sessions WHERE session_hash=?",
            (session_hash,),
        )


def oauth_redirect_uri():
    redirect_uri = os.getenv("INSTAGRAM_REDIRECT_URI", "").strip()
    if not redirect_uri:
        raise RuntimeError(
            "INSTAGRAM_REDIRECT_URI must be set to the public HTTPS OAuth callback."
        )
    try:
        parsed_uri = urlsplit(redirect_uri)
    except ValueError as exc:
        raise RuntimeError(
            "INSTAGRAM_REDIRECT_URI must be a valid callback URL."
        ) from exc

    hostname = (parsed_uri.hostname or "").lower()
    is_localhost = hostname in ("localhost", "127.0.0.1", "::1")

    # Allow http://localhost and http://127.0.0.1 for local development.
    # Meta permits plain-HTTP localhost redirect URIs in developer mode.
    # All non-localhost URIs must use HTTPS.
    if is_localhost:
        allowed_schemes = ("http", "https")
    else:
        allowed_schemes = ("https",)

    if (
        parsed_uri.scheme not in allowed_schemes
        or not parsed_uri.hostname
        or parsed_uri.username
        or parsed_uri.password
        or parsed_uri.path != "/auth/instagram/callback"
        or parsed_uri.query
        or parsed_uri.fragment
    ):
        if is_localhost:
            raise RuntimeError(
                "INSTAGRAM_REDIRECT_URI for localhost must be "
                "http://localhost:<port>/auth/instagram/callback"
            )
        raise RuntimeError(
            "INSTAGRAM_REDIRECT_URI must be an HTTPS URL ending in "
            "/auth/instagram/callback."
        )
    return redirect_uri


def instagram_oauth_url(state):
    app_id = os.getenv("META_APP_ID", "").strip()
    config_id = os.getenv("META_LOGIN_CONFIG_ID", "").strip()
    if not app_id or not config_id:
        raise RuntimeError("META_APP_ID and META_LOGIN_CONFIG_ID are required for Instagram OAuth.")
    version = os.getenv("META_API_VERSION", "v26.0").strip()
    params = {
        "client_id": app_id,
        "config_id": config_id,
        "redirect_uri": oauth_redirect_uri(),
        "response_type": "code",
        "state": state,
    }
    return f"https://www.facebook.com/{version}/dialog/oauth?{urlencode(params)}"


def secure_cookie_for(request):
    # Render sits behind Vercel's HTTPS proxy. Use the original browser
    # protocol when deciding whether cookies can be marked Secure.
    forwarded_proto = request.headers.get("x-forwarded-proto", "")
    forwarded_proto = forwarded_proto.split(",", 1)[0].strip().lower()
    if request.url.scheme == "https" or forwarded_proto == "https":
        return True
    host = request.url.hostname
    return bool(
        host not in ("localhost", "127.0.0.1", "::1")
        and os.getenv("PUBLIC_BASE_URL", "").strip().startswith("https://")
    )


def session_cookie_options(request):
    return {
        "key": SESSION_COOKIE,
        "httponly": True,
        "secure": secure_cookie_for(request),
        "samesite": "lax",
        "path": "/",
        "max_age": int(SESSION_TTL.total_seconds()),
    }


def oauth_nonce_cookie_options(request):
    return {
        "key": OAUTH_NONCE_COOKIE,
        "httponly": True,
        "secure": secure_cookie_for(request),
        "samesite": "lax",
        # Keep the browser binding available to the callback after Meta's
        # top-level redirect. A root path also avoids cookie path handling
        # differences across reverse proxies and callback URL rewrites.
        "path": "/",
        "max_age": int(OAUTH_STATE_TTL.total_seconds()),
    }


def media_signature(user_id, filename, expires_at):
    key = os.getenv("TOKEN_ENCRYPTION_KEY", "").strip()
    if not key:
        raise RuntimeError("TOKEN_ENCRYPTION_KEY must be configured before signing media URLs.")
    _fernet()
    try:
        signing_key = base64.urlsafe_b64decode(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise RuntimeError("TOKEN_ENCRYPTION_KEY must be a valid Fernet key.") from exc
    message = f"{user_id}\n{filename}\n{expires_at}".encode("utf-8")
    return hmac.new(signing_key, message, hashlib.sha256).hexdigest()


def valid_media_signature(user_id, filename, expires_at, signature):
    try:
        if int(expires_at) < int(utc_now().timestamp()):
            return False
    except (TypeError, ValueError):
        return False
    try:
        expected = media_signature(user_id, filename, expires_at)
    except RuntimeError:
        return False
    return hmac.compare_digest(expected, signature or "")


def permanent_media_signature(user_id, filename):
    """Create a stable capability signature for durable Instagram image URLs."""
    key = os.getenv("TOKEN_ENCRYPTION_KEY", "").strip()
    if not key:
        raise RuntimeError("TOKEN_ENCRYPTION_KEY must be configured before signing media URLs.")
    _fernet()
    try:
        signing_key = base64.urlsafe_b64decode(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise RuntimeError("TOKEN_ENCRYPTION_KEY must be a valid Fernet key.") from exc
    message = f"public-instagram-media\n{user_id}\n{filename}".encode("utf-8")
    return hmac.new(signing_key, message, hashlib.sha256).hexdigest()


def valid_permanent_media_signature(user_id, filename, signature):
    try:
        expected = permanent_media_signature(user_id, filename)
    except RuntimeError:
        return False
    return hmac.compare_digest(expected, signature or "")
