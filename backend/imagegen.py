import os
import re
import time
import hashlib
import random
import uuid
import requests
import io
import json
import base64
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlsplit, urlunsplit
from dotenv import load_dotenv
load_dotenv()
UNSPLASH_API = "https://api.unsplash.com/search/photos"
BASE = Path(__file__).resolve().parent
PROJECT_ROOT = BASE.parent
OUTPUTS = Path(os.getenv("OUTPUTS_DIR", str(PROJECT_ROOT / "outputs")))
CF_MODEL = "@cf/black-forest-labs/flux-1-schnell"


class CloudflareImageGenerationError(RuntimeError):
    """A safe, classified Cloudflare image error for bounded caller retries."""

    def __init__(self, message, *, status_code=None, permanent=False, provider_code=None,
                 quota_exhausted=False):
        super().__init__(message)
        self.status_code = status_code
        self.permanent = permanent
        self.provider_code = provider_code
        self.quota_exhausted = quota_exhausted


def _cloudflare_error(response, api_token):
    """Return complete, sanitized provider errors and the first provider code."""
    code = None
    message = "Cloudflare rejected the image request."
    try:
        payload = response.json()
        errors = payload.get("errors") or []
        if errors:
            code = errors[0].get("code")
            message = json.dumps({"errors": errors, "messages": payload.get("messages", [])}, ensure_ascii=False)
        else:
            message = json.dumps(payload, ensure_ascii=False)
    except (ValueError, AttributeError, TypeError):
        try:
            message = str(getattr(response, "text", "") or message)
        except Exception:
            pass
    message = message.replace(api_token, "[redacted]")
    normalized = message.casefold()
    # A 429 and provider code 3036 are not enough for this app to conclude that
    # this account's daily allocation is exhausted. Keep the provider message
    # for diagnostics and let the bounded transient retry policy handle it.
    ambiguous_account_limit = getattr(response, "status_code", None) == 429 and str(code) in ("3036", "4006")
    quota_exhausted = getattr(response, "status_code", None) == 402 or (not ambiguous_account_limit and (
        "quota" in normalized and any(word in normalized for word in ("exceed", "exhaust", "limit", "reached"))
    ) or any(marker in normalized for marker in (
        "usage limit exceeded", "daily limit reached", "monthly limit reached",
        "billing limit", "insufficient credits", "credit limit reached",
    )))
    return code, message, quota_exhausted


def stable_diffusion_dimensions(image_format="portrait"):
    if image_format == "portrait":
        return 512, 640
    if image_format == "square":
        return 512, 512
    raise ValueError("Image format must be portrait or square.")


def cloudflare_image_status():
    """Return safe configuration state; never return credentials."""
    return {
        "provider": "cloudflare-workers-ai",
        "model": CF_MODEL,
        "configured": bool(
            os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip()
            and os.getenv("CLOUDFLARE_API_TOKEN", "").strip()
        ),
    }


def _topic_specific_image_prompt(prompt, topic):
    """Keep FLUX focused on the story subject and vary its visual framing."""
    topic = str(topic or "current affairs").strip()
    prompt = str(prompt or "").strip()
    framing = random.choice((
        "Use a cinematic wide editorial frame with a clear foreground subject.",
        "Use an intimate close editorial frame with tactile details.",
        "Use a documentary street-level frame with natural, candid lighting.",
        "Use a refined studio still-life frame with strong, simple shapes.",
        "Use an architectural frame with layered depth and natural light.",
        "Use an atmospheric environmental portrait with an expressive setting.",
    ))
    return (
        f"News topic: {topic}. Create an original vertical 4:5 editorial photograph "
        "that clearly depicts the central real subject, event, product, place, or "
        "activity in this specific topic. Make the subject unmistakable and choose "
        "visual details that belong to this story; do not substitute an unrelated "
        "generic technology or office scene. When the topic names a company, show "
        "its relevant product, service, facility, or recognizable industry context. "
        "When it concerns technology, show the specific device, system, or real-world "
        "application. Never default to a person at a laptop, coding, or an office. "
        f"Art direction for this image: {framing} "
        f"Additional visual direction: {prompt}. Single coherent scene, photorealistic, "
        "no text, letters, logos, collage, grid, or watermark."
    )


def cloudflare_flux_image(prompt, topic="", image_format="portrait"):
    """Generate one validated Instagram image with Cloudflare Workers AI only."""
    from PIL import Image, UnidentifiedImageError

    account_id = os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip()
    api_token = os.getenv("CLOUDFLARE_API_TOKEN", "").strip()
    if not account_id or not api_token:
        raise RuntimeError("Cloudflare FLUX image generation is not configured.")
    if image_format not in ("portrait", "square"):
        raise ValueError("Image format must be portrait or square.")
    endpoint = (
        "https://api.cloudflare.com/client/v4/accounts/"
        f"{account_id}/ai/run/{CF_MODEL}"
    )
    response = None
    for attempt in range(3):
        response = requests.post(
            endpoint,
            headers={"Authorization": f"Bearer {api_token}", "Content-Type": "application/json"},
            json={
                "prompt": _topic_specific_image_prompt(prompt, topic),
                "steps": 4,
            },
            timeout=(15, 120),
        )
        if response.status_code != 429 and response.status_code < 500:
            break
        code, message, quota_exhausted = _cloudflare_error(response, api_token)
        if quota_exhausted:
            raise CloudflareImageGenerationError(
                f"Cloudflare Workers AI rejected the request (HTTP {response.status_code}, provider code {code}): {message}",
                status_code=response.status_code, permanent=True, provider_code=code,
                quota_exhausted=True,
            )
        transient_capacity = (
            response.status_code >= 500
            or str(code) == "3040"
            or "capacity" in message.casefold()
        )
        if attempt < 2 and transient_capacity:
            import logging
            logging.getLogger(__name__).warning(
                "cloudflare_flux_retry status=%s provider_code=%s attempt=%s",
                response.status_code, code, attempt + 1,
            )
            retry_after = response.headers.get("Retry-After", "1") if hasattr(response, "headers") else "1"
            try:
                delay = min(30.0, max(0.0, float(retry_after)))
            except (TypeError, ValueError):
                try:
                    retry_at = parsedate_to_datetime(str(retry_after)).timestamp()
                    delay = min(30.0, max(0.0, retry_at - time.time()))
                except (TypeError, ValueError, OverflowError):
                    delay = 1.0
            time.sleep(delay)
            continue
        raise CloudflareImageGenerationError(
            f"Cloudflare Workers AI request failed (HTTP {response.status_code}, provider code {code}): {message}",
            status_code=response.status_code, permanent=False, provider_code=code,
        )
    if not response.ok:
        # Avoid response headers and request details: these can contain credentials.
        code, detail, quota_exhausted = _cloudflare_error(response, api_token)
        if response.status_code in (401, 403):
            detail = f"Cloudflare rejected the configured API token or account access; provider_response={detail}"
        if response.status_code in (402, 403) or quota_exhausted:
            raise CloudflareImageGenerationError(
                f"Cloudflare image generation unavailable (HTTP {response.status_code}, provider code {code}): {detail}",
                status_code=response.status_code,
                permanent=response.status_code != 429,
                provider_code=code,
                quota_exhausted=quota_exhausted,
            )
        raise CloudflareImageGenerationError(
                f"Cloudflare image generation failed (HTTP {response.status_code}, provider code {code}): {detail}",
            status_code=response.status_code,
            permanent=400 <= response.status_code < 500 and response.status_code != 429,
            provider_code=code,
        )
    try:
        payload = response.json()
        encoded = (payload.get("result") or {}).get("image")
        if not payload.get("success", True) or not encoded:
            if payload.get("errors"):
                code, detail, quota_exhausted = _cloudflare_error(response, api_token)
                raise CloudflareImageGenerationError(
                    f"Cloudflare image generation failed (HTTP {response.status_code}, provider code {code}): {detail}",
                    status_code=response.status_code,
                    permanent=False,
                    provider_code=code,
                    quota_exhausted=quota_exhausted,
                )
            raise ValueError("missing image data")
        image_bytes = base64.b64decode(encoded, validate=True)
        with Image.open(io.BytesIO(image_bytes)) as image:
            image.verify()
        with Image.open(io.BytesIO(image_bytes)) as image:
            image = image.convert("RGB")
            if image.width < 320 or image.height < 400:
                raise ValueError("image dimensions are too small")
            # Save as a real, validated JPEG suitable for Instagram media upload.
            OUTPUTS.mkdir(parents=True, exist_ok=True)
            path = OUTPUTS / f"trendpilot_cf_{uuid.uuid4().hex}.jpg"
            image.save(path, format="JPEG", quality=92, optimize=True)
        from media_storage import store_file
        store_file(path, OUTPUTS)
        return str(path)
    except (ValueError, TypeError, UnidentifiedImageError, OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("Cloudflare returned an invalid image response.") from exc


def persist_image(image_url):
    if not image_url.startswith("https://"):
        raise RuntimeError("Image URL must use HTTPS.")

    OUTPUTS.mkdir(parents=True, exist_ok=True)
    try:
        with requests.get(image_url, stream=True, timeout=60) as response:
            response.raise_for_status()
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
            extensions = {
                "image/jpeg": ".jpg",
                "image/png": ".png",
                "image/webp": ".webp",
            }
            extension = extensions.get(content_type)
            if not extension:
                url_extension = Path(urlparse(image_url).path).suffix.lower()
                extension = url_extension if url_extension in (".jpg", ".jpeg", ".png", ".webp") else ".jpg"

            chunks = []
            total = 0
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > 20 * 1024 * 1024:
                    raise RuntimeError("Image download exceeds the 20 MB limit.")
                chunks.append(chunk)
    except requests.RequestException as exc:
        raise RuntimeError(f"Could not download generated image: {exc}") from exc

    if not chunks:
        raise RuntimeError("Image download returned an empty file.")

    image_bytes = b"".join(chunks)
    if not (
        image_bytes.startswith(b"\xff\xd8\xff")
        or image_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        or (
            len(image_bytes) >= 12
            and image_bytes[:4] == b"RIFF"
            and image_bytes[8:12] == b"WEBP"
        )
    ):
        raise RuntimeError("Downloaded file is not a supported image.")

    if image_bytes.startswith(b"\xff\xd8\xff"):
        extension = ".jpg"
    elif image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        extension = ".png"
    else:
        extension = ".webp"

    output_path = OUTPUTS / f"trendpilot_{uuid.uuid4().hex}{extension}"
    output_path.write_bytes(image_bytes)
    from media_storage import store_file
    store_file(output_path, OUTPUTS)
    return str(output_path)


def _normalized_image_reference(value):
    value = str(value or "").strip()
    parsed = urlsplit(value)
    if parsed.scheme and parsed.netloc:
        return f"url:{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path}"
    filename = Path(parsed.path or value).name
    return f"path:{filename.casefold()}" if filename else ""


def _excluded_image_hashes(excluded_images):
    hashes = set()
    for image in excluded_images or ():
        image = str(image or "").strip()
        if not image or image.startswith(("http://", "https://")):
            continue
        path = Path(image)
        if not path.is_file():
            path = OUTPUTS / Path(urlparse(image).path).name
        if not path.is_file():
            continue
        digest = hashlib.sha256()
        with path.open("rb") as image_file:
            for chunk in iter(lambda: image_file.read(64 * 1024), b""):
                digest.update(chunk)
        hashes.add(digest.hexdigest())
    return hashes


def _file_hash(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as image_file:
        for chunk in iter(lambda: image_file.read(64 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def search_terms(topic):
    topic = re.sub(r"\s*[-|?]\s*.*$", "", topic or "")
    words = re.findall(r"[a-zA-Z0-9]+", topic)
    return list(dict.fromkeys([
        " ".join(words[:8]),
        " ".join(words[:5]),
        " ".join(words[:3]),
        "India trending news photography",
    ]))


def _topic_search_terms(topic):
    topic = re.sub(r"\s*[-|?]\s*.*$", "", str(topic or "")).strip()
    words = re.findall(r"[a-zA-Z0-9]+", topic)
    return list(dict.fromkeys(
        query for query in (
            topic,
            " ".join(words[:6]),
            " ".join(words[:4]),
        ) if query
    ))


def _unsplash_attribution_url(value):
    parsed = urlsplit(str(value or "").strip())
    if (
        parsed.scheme != "https"
        or parsed.hostname not in ("unsplash.com", "www.unsplash.com")
    ):
        raise RuntimeError("Unsplash returned an invalid attribution link.")
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.update({"utm_source": "trendpilot_ai", "utm_medium": "referral"})
    return urlunsplit((
        parsed.scheme,
        parsed.netloc,
        parsed.path,
        urlencode(query),
        parsed.fragment,
    ))


def search_unsplash_photo(topic, excluded_photo_ids=None):
    """Return a hotlinked Unsplash photo and attribution for a suggested post."""
    key = os.getenv("UNSPLASH_ACCESS_KEY")
    if not key:
        raise RuntimeError("UNSPLASH_ACCESS_KEY is missing.")

    excluded_photo_ids = {str(photo_id) for photo_id in (excluded_photo_ids or ())}
    headers = {"Authorization": f"Client-ID {key}"}
    last_error = None
    for query in _topic_search_terms(topic):
        for attempt in range(3):
            try:
                response = requests.get(
                    UNSPLASH_API,
                    headers=headers,
                    params={
                        "query": query,
                        "orientation": "portrait",
                        "per_page": 10,
                        "content_filter": "high",
                    },
                    timeout=30,
                )
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt < 2:
                        time.sleep(min(20, 2 ** (attempt + 1)) + random.random())
                        continue
                response.raise_for_status()
                photos = response.json().get("results", [])
                for photo in photos:
                    photo_id = str(photo.get("id") or "").strip()
                    image_url = str(photo.get("urls", {}).get("regular") or "").strip()
                    if (
                        not photo_id
                        or photo_id in excluded_photo_ids
                        or not image_url
                    ):
                        continue
                    image = urlsplit(image_url)
                    if image.scheme != "https" or image.hostname != "images.unsplash.com":
                        continue

                    user = photo.get("user") or {}
                    photographer_name = str(user.get("name") or "").strip()
                    profile_url = _unsplash_attribution_url(
                        (user.get("links") or {}).get("html")
                    )
                    photo_url = _unsplash_attribution_url(
                        (photo.get("links") or {}).get("html")
                    )
                    download_location = str(
                        (photo.get("links") or {}).get("download_location") or ""
                    ).strip()
                    download = urlsplit(download_location)
                    if (
                        not photographer_name
                        or download.scheme != "https"
                        or download.hostname != "api.unsplash.com"
                    ):
                        raise RuntimeError(
                            "Unsplash returned incomplete photo attribution or tracking data."
                        )

                    # Unsplash requires this event when a photo is selected for use.
                    tracked = requests.get(
                        download_location,
                        headers=headers,
                        timeout=30,
                    )
                    tracked.raise_for_status()
                    return {
                        "photo_id": photo_id,
                        "image_url": image_url,
                        "photographer_name": photographer_name,
                        "photographer_url": profile_url,
                        "source_url": photo_url,
                    }
                break
            except requests.RequestException as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(2 ** (attempt + 1))
                    continue
                break

    if last_error:
        raise RuntimeError("Unsplash photo search failed after retries.") from last_error
    raise RuntimeError(f"No relevant Unsplash photo found for: {topic}")


def unsplash_search(topic, excluded_images=None):
    key = os.getenv("UNSPLASH_ACCESS_KEY")
    if not key:
        raise RuntimeError("UNSPLASH_ACCESS_KEY is missing.")
    excluded_images = excluded_images or set()
    excluded_references = {
        reference
        for reference in (_normalized_image_reference(image) for image in excluded_images)
        if reference
    }
    excluded_references.update(
        str(image).strip()
        for image in excluded_images
        if str(image).strip().startswith("unsplash:")
    )
    excluded_hashes = _excluded_image_hashes(excluded_images)
    headers = {"Authorization": f"Client-ID {key}"}
    last_error = None
    for query in search_terms(topic):
        if not query:
            continue
        for attempt in range(3):
            try:
                response = requests.get(
                    UNSPLASH_API,
                    headers=headers,
                    params={
                        "query": query,
                        "orientation": "portrait",
                        "per_page": 10,
                        "content_filter": "high",
                    },
                    timeout=30,
                )
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt < 2:
                        time.sleep(min(20, 2 ** (attempt + 1)) + random.random())
                        continue
                response.raise_for_status()
                photos = response.json().get("results", [])
                for photo in photos:
                    image_url = photo.get("urls", {}).get("regular")
                    image_id = f"unsplash:{photo.get('id')}" if photo.get("id") else ""
                    if not image_url or not image_url.startswith("https://"):
                        continue
                    if (
                        _normalized_image_reference(image_url) in excluded_references
                        or (image_id and image_id in excluded_references)
                    ):
                        continue
                    candidate = Path(persist_image(image_url))
                    if _file_hash(candidate) in excluded_hashes:
                        candidate.unlink()
                        continue
                    print(f"Unsplash image found: {query}")
                    return str(candidate)
                break
            except requests.RequestException as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(2 ** (attempt + 1))
                    continue
                print(f"Unsplash search failed ({query}): {exc}")
    if last_error:
        print(f"Unsplash exhausted retries: {last_error}")
    return None
def create_ai_post_image(prompt, topic):
    image = cloudflare_flux_image(prompt, topic, image_format="portrait")
    path = Path(image)
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError("AI image generation did not produce a usable image file.")
    return str(path)
def create_post_image(prompt, topic, excluded_images=None):
    provider = os.getenv("IMAGE_PROVIDER", "cloudflare").strip().lower()
    if provider not in ("cloudflare", "cloudflare-workers-ai", "flux-1-schnell"):
        raise RuntimeError(
            "Image generation is restricted to Cloudflare Workers AI FLUX Schnell. "
            "Set IMAGE_PROVIDER=cloudflare; no other provider will be used."
        )
    return cloudflare_flux_image(prompt, topic, image_format="portrait")


def create_reel_image(prompt, topic):
    """Generate a Reel scene with the configured free Cloudflare FLUX provider."""
    provider = os.getenv("IMAGE_PROVIDER", "cloudflare").strip().lower()
    if provider not in ("cloudflare", "cloudflare-workers-ai", "flux-1-schnell"):
        raise RuntimeError("Reel image generation is restricted to Cloudflare Workers AI FLUX Schnell.")
    return cloudflare_flux_image(prompt, topic, image_format="portrait")
