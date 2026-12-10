import os
import re
import time
import base64
import hashlib
import random
import uuid
import requests
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlsplit, urlunsplit
from dotenv import load_dotenv
load_dotenv()
UNSPLASH_API = "https://api.unsplash.com/search/photos"
BASE = Path(__file__).resolve().parent
OUTPUTS = Path(os.getenv("OUTPUTS_DIR", str(BASE / "outputs")))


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
    topic = re.sub(r"\s*[-|–]\s*.*$", "", topic or "")
    words = re.findall(r"[a-zA-Z0-9]+", topic)
    return list(dict.fromkeys([
        " ".join(words[:8]),
        " ".join(words[:5]),
        " ".join(words[:3]),
        "India trending news photography",
    ]))


def _topic_search_terms(topic):
    topic = re.sub(r"\s*[-|–]\s*.*$", "", str(topic or "")).strip()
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
def openai_image_fallback(prompt, topic):
    api_key = (
        os.getenv("IMAGE_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or os.getenv("AI_API_KEY")
    )
    base = os.getenv(
        "IMAGE_BASE_URL",
        "https://api.openai.com/v1"
    ).rstrip("/")
    model = os.getenv("IMAGE_MODEL", "gpt-image-1").strip()
    if not api_key:
        raise RuntimeError(
            "Image fallback unavailable: IMAGE_API_KEY or OPENAI_API_KEY is missing."
        )
    endpoint = (
        base if base.endswith("/images/generations")
        else base + "/images/generations"
    )
    OUTPUTS.mkdir(parents=True, exist_ok=True)
    response = requests.post(
        endpoint,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": model,
            "prompt": (
                f"{prompt}\n"
                "Create one original photorealistic editorial Instagram image. "
                "Vertical 4:5 composition. No text, logos, collage or grid."
            ),
            "size": "1024x1536",
            "n": 1,
        },
        timeout=180,
    )
    if not response.ok:
        raise RuntimeError(
            f"Image API HTTP {response.status_code}: {response.text[:1500]}"
        )
    result = response.json()
    images = result.get("data", [])
    if not images:
        raise RuntimeError("Image API returned no image.")
    image_data = images[0].get("b64_json")
    if not image_data:
        image_url = images[0].get("url")
        if image_url and image_url.startswith("https://"):
            return image_url
        raise RuntimeError("Image API returned neither image data nor a usable URL.")
    try:
        decoded = base64.b64decode(image_data, validate=True)
    except (ValueError, TypeError) as exc:
        raise RuntimeError("Image API returned invalid base64 image data.") from exc
    if decoded.startswith(b"\xff\xd8\xff"):
        extension = ".jpg"
    elif decoded.startswith(b"\x89PNG\r\n\x1a\n"):
        extension = ".png"
    elif len(decoded) >= 12 and decoded[:4] == b"RIFF" and decoded[8:12] == b"WEBP":
        extension = ".webp"
    else:
        raise RuntimeError("Image API returned an unsupported image format.")
    filename = f"trendpilot_{int(time.time())}_{random.randint(1000,9999)}{extension}"
    output_path = OUTPUTS / filename
    output_path.write_bytes(decoded)
    print(f"OpenAI image generated: {output_path}")
    return str(output_path)


def create_ai_post_image(prompt, topic):
    image = openai_image_fallback(prompt, topic)
    if str(image).startswith("https://"):
        image = persist_image(image)
    path = Path(image)
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError("AI image generation did not produce a usable image file.")
    return str(path)
def create_post_image(prompt, topic, excluded_images=None):
    try:
        image = unsplash_search(topic, excluded_images)
        if image:
            return image
    except Exception as exc:
        print(f"Unsplash unavailable: {exc}")
    print("Trying OpenAI image-generation fallback...")
    image = openai_image_fallback(prompt, topic)
    if str(image).startswith("https://"):
        return persist_image(image)
    return image
