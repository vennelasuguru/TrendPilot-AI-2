import os
import json
import time
import random
import requests
def generate_post(topic, source="", recommendation_context=None):
    api_key = (
        os.getenv("AI_API_KEY")
        or os.getenv("GOOGLE_API_KEY")
        or os.getenv("OPENAI_API_KEY")
    )
    base = os.getenv(
        "AI_BASE_URL",
        "https://api.openai.com/v1"
    ).rstrip("/")
    model = os.getenv("AI_MODEL", "gpt-4.1-mini").strip()
    if not api_key:
        raise RuntimeError("AI_API_KEY or GOOGLE_API_KEY is missing.")
    endpoint = (
        base if base.endswith("/chat/completions")
        else base + "/chat/completions"
    )
    prompt = f"""Create one high-quality Instagram single-image social post.
Trend: {topic}
Source: {source}
Return JSON only with keys:
caption, hashtags (array of 8-12 strings without #), image_prompt.
Rules:
- Write the caption in natural, professional English.
- Make the caption specific to the topic, with a useful call to action when appropriate.
- Use a concise but substantive caption.
- Do not put hashtags in the caption; return them in the hashtags array only.
- Do not repeat the topic as a generic caption.
- Factual and not misleading.
- No invented statistics.
- Useful, brand-safe tone.
- Return relevant hashtags only; do not repeat or pad them with unrelated tags.
- Image prompt must describe ONE original photorealistic
  editorial social-media image.
- Make the image unmistakably specific to the trend: depict its named company,
  product, person, place, event, or activity and use accurate story-related
  visual details. For company news, show relevant products, facilities, or
  industry context; for technology news, show the specific technology or its
  real-world use. Never use a generic person-at-a-laptop, coding, or office scene
  unless that is genuinely the subject of the trend.
- Choose a different camera framing, setting, and visual treatment for each
  topic, based on what best illustrates that story.
- No collage, grid, slides, text or logos.
- Vertical 4:5 composition.
"""
    recommendation_mode = recommendation_context is not None
    if recommendation_mode:
        prompt += f"""
Recommendation evidence:
{recommendation_context}
Also return these keys:
suggested_topic, content_category, visual_style, recommendation_reason,
reach_potential.
The image_prompt must follow the chosen visual_style.
suggested_topic must be a short, specific, original angle inspired by the
provided topic, not a restatement of it or a copy of an existing post.
No historical image-style performance is supplied; do not claim a visual style
performed well. Choose a fresh style for this post.
reach_potential must be exactly one of "High", "Moderate", or "Experimental".
This is a qualitative AI prediction, not actual or guaranteed reach. Do not
include numeric reach estimates or claim that unavailable Instagram metrics
were observed. Explain the recommendation using the supplied trend and
qualitative evidence only.
"""
    payload = {
        "model": model,
        "temperature": 0.75,
        "response_format": {"type": "json_object"},
        "messages": [
            {
                "role": "system",
                "content": "You are an expert social media strategist and visual art director. Return valid JSON only."
            },
            {
                "role": "user",
                "content": prompt
            }
        ]
    }
    last_error = None
    for attempt in range(6):
        try:
            response = requests.post(
                endpoint,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json"
                },
                json=payload,
                timeout=90
            )
            if response.status_code == 429 or response.status_code >= 500:
                retry_after = response.headers.get("Retry-After")
                try:
                    delay = float(retry_after) if retry_after else min(60, 3 * (2 ** attempt))
                except ValueError:
                    delay = min(60, 3 * (2 ** attempt))
                last_error = RuntimeError(
                    f"AI API HTTP {response.status_code}: {response.text[:1000]}"
                )
                if attempt < 5:
                    time.sleep(min(60, delay) + random.uniform(0, 1))
                    continue
                raise last_error
            if not response.ok:
                raise RuntimeError(
                    f"AI API HTTP {response.status_code}: {response.text[:2000]}"
                )
            result = response.json()
            choices = result.get("choices", [])
            if not choices:
                raise RuntimeError("AI API returned no choices.")
            raw = choices[0].get("message", {}).get("content", "")
            if isinstance(raw, list):
                raw = "".join(
                    item.get("text", "")
                    for item in raw
                    if isinstance(item, dict)
                )
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise RuntimeError("AI returned invalid JSON structure.")
            data["caption"] = str(data.get("caption", "")).strip()
            raw_hashtags = data.get("hashtags", [])
            if not isinstance(raw_hashtags, list):
                raise RuntimeError("AI returned hashtags in an invalid format.")
            data["hashtags"] = [
                str(x).lstrip("#").strip()
                for x in raw_hashtags
                if str(x).strip()
            ]
            data["image_prompt"] = str(
                data.get("image_prompt", "")
            ).strip()
            if not data["caption"] or not data["image_prompt"]:
                raise RuntimeError("AI returned incomplete post content.")
            if not data["hashtags"]:
                raise RuntimeError("AI returned no hashtags.")
            if recommendation_mode:
                for key in (
                    "suggested_topic",
                    "content_category",
                    "visual_style",
                    "recommendation_reason",
                ):
                    data[key] = str(data.get(key, "")).strip()
                    if not data[key]:
                        raise RuntimeError(f"AI returned no {key.replace('_', ' ')}.")
                data["reach_potential"] = str(data.get("reach_potential", "")).strip()
                if data["reach_potential"] not in ("High", "Moderate", "Experimental"):
                    raise RuntimeError("AI returned an invalid reach potential.")
            return data
        except requests.RequestException as exc:
            last_error = exc
            if attempt < 5:
                time.sleep(min(60, 3 * (2 ** attempt)))
                continue
            raise RuntimeError(
                f"AI connection failed after retries: {exc}"
            ) from exc
    raise RuntimeError(f"AI generation failed: {last_error}")
