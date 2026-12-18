import os
import json
import requests
import time
from pathlib import Path
GRAPH = "https://graph.facebook.com"
def publishing_status():
    auto = os.getenv("AUTO_PUBLISH", "false").lower() in ("1", "true", "yes", "on")
    return {
        "auto_publish": auto,
        "targets": ["instagram"],
        "instagram_configured": bool(
            os.getenv("META_APP_ID", "")
            and os.getenv("META_APP_SECRET", "")
            and os.getenv("META_LOGIN_CONFIG_ID", "")
        ),
        "public_base_url_configured": os.getenv("PUBLIC_BASE_URL", "").startswith("https://"),
        "api_version": os.getenv("META_API_VERSION", "v26.0"),
    }
def publish_post(post, *, access_token, ig_user_id, image_url=None):
    token = str(access_token or "").strip()
    ig = str(ig_user_id or "").strip()
    base = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
    version = os.getenv("META_API_VERSION", "v26.0")
    if not token:
        raise RuntimeError("The user's Instagram authorization token is missing.")
    if not ig:
        raise RuntimeError("The connected Instagram account ID is missing.")
    if not base.startswith("https://"):
        raise RuntimeError("PUBLIC_BASE_URL must be a public HTTPS URL.")
    caption = post.get("caption") or ""
    tags = post.get("hashtags") or []
    if isinstance(tags, str):
        try:
            tags = json.loads(tags)
        except (json.JSONDecodeError, TypeError) as exc:
            raise RuntimeError("Stored Instagram hashtags are not valid JSON.") from exc
    if not isinstance(tags, list):
        raise RuntimeError("Stored Instagram hashtags must be a list.")
    hashtag_text = " ".join(
        tag if str(tag).startswith("#") else f"#{tag}"
        for tag in tags
        if str(tag)
    )
    full_caption = "\n\n".join(
        part for part in (caption, hashtag_text) if part
    )
    if len(full_caption) > 2200:
        raise RuntimeError("Instagram captions must be 2,200 characters or fewer.")

    def response_text(response, limit):
        return str(response.text or "").replace(token, "[redacted]")[:limit]

    if str(post.get("post_type") or "post").casefold() == "reel":
        if not image_url or not str(image_url).startswith("https://"):
            raise RuntimeError("Instagram Reels require a public HTTPS video URL.")
        try:
            create = requests.post(
                f"{GRAPH}/{version}/{ig}/media",
                data={
                    "media_type": "REELS",
                    "video_url": str(image_url),
                    "caption": full_caption,
                    "share_to_feed": "true",
                    "access_token": token,
                },
                timeout=60,
            )
            if not create.ok:
                raise RuntimeError(
                    f"Instagram Reel container creation failed ({create.status_code}): "
                    f"{response_text(create, 1500)}"
                )
            container_id = create.json().get("id")
            if not container_id:
                raise RuntimeError("Instagram returned no Reel container ID.")
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                status = requests.get(
                    f"{GRAPH}/{version}/{container_id}",
                    params={"fields": "status_code,status", "access_token": token},
                    timeout=30,
                )
                if not status.ok:
                    raise RuntimeError(
                        f"Instagram Reel processing check failed ({status.status_code}): "
                        f"{response_text(status, 1000)}"
                    )
                status_data = status.json()
                status_code = status_data.get("status_code")
                if status_code == "FINISHED":
                    break
                if status_code in ("ERROR", "EXPIRED"):
                    raise RuntimeError(
                        f"Instagram could not process the Reel: "
                        f"{status_data.get('status') or status_code}"
                    )
                time.sleep(5)
            else:
                raise RuntimeError("Instagram Reel processing timed out. Retry after checking the account.")
            publish = requests.post(
                f"{GRAPH}/{version}/{ig}/media_publish",
                data={"creation_id": container_id, "access_token": token},
                timeout=60,
            )
            if not publish.ok:
                raise RuntimeError(
                    f"Instagram Reel publishing failed ({publish.status_code}): "
                    f"{response_text(publish, 1500)}"
                )
            media_id = publish.json().get("id")
            if not media_id:
                raise RuntimeError("Instagram did not return a published Reel media ID.")
            return {"instagram_id": str(media_id)}
        except requests.RequestException as exc:
            raise RuntimeError(f"Instagram Reel connection error: {exc}") from exc

    image_path = str(post.get("image_path") or "")
    if image_url:
        if not str(image_url).startswith("https://"):
            raise RuntimeError("Instagram requires an HTTPS image URL.")
        image_url = str(image_url)
    elif image_path.startswith("https://"):
        image_url = image_path
    elif image_path.startswith("http://"):
        raise RuntimeError("Instagram requires an HTTPS image URL.")
    elif image_path.startswith("/media/"):
        filename = Path(image_path).name
        if not filename or image_path != f"/media/{filename}":
            raise RuntimeError("Invalid generated image reference.")
        image_url = f"{base}/media/{filename}"
    else:
        local_path = Path(image_path)
        if not local_path.is_file():
            local_path = Path(os.getenv("OUTPUTS_DIR", "outputs")) / local_path.name
        if not local_path.is_file():
            raise RuntimeError(f"Generated image file not found: {image_path}")
        image_url = f"{base}/media/{local_path.name}"
    try:
        create = requests.post(
            f"{GRAPH}/{version}/{ig}/media",
            data={
                "image_url": image_url,
                "caption": full_caption,
                "access_token": token,
            },
            timeout=60,
        )
        if not create.ok:
            raise RuntimeError(
                f"Instagram media creation failed ({create.status_code}): "
                f"{response_text(create, 1500)}"
            )
        try:
            creation_id = create.json().get("id")
        except (ValueError, AttributeError) as exc:
            raise RuntimeError("Instagram returned invalid media-creation JSON.") from exc
        if not creation_id:
            raise RuntimeError(f"Instagram returned no creation ID: {response_text(create, 1000)}")
        publish = requests.post(
            f"{GRAPH}/{version}/{ig}/media_publish",
            data={
                "creation_id": creation_id,
                "access_token": token,
            },
            timeout=60,
        )
        if not publish.ok:
            raise RuntimeError(
                f"Instagram media publishing failed ({publish.status_code}): "
                f"{response_text(publish, 1500)}"
            )
        try:
            instagram_id = publish.json().get("id")
        except (ValueError, AttributeError) as exc:
            raise RuntimeError("Instagram returned invalid media-publishing JSON.") from exc
        if not instagram_id:
            raise RuntimeError(f"Instagram returned no published ID: {response_text(publish, 1000)}")
        return {"instagram_id": instagram_id}
    except requests.RequestException as exc:
        raise RuntimeError(f"Instagram connection error: {exc}") from exc
