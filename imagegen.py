
import os
import re
import requests
from dotenv import load_dotenv

load_dotenv()

UNSPLASH_API = "https://api.unsplash.com/search/photos"


def search_terms(topic):
    topic = re.sub(r"\s*[-|–]\s*.*$", "", topic or "")
    words = re.findall(r"[a-zA-Z0-9]+", topic)
    return [
        " ".join(words[:8]),
        " ".join(words[:5]),
        " ".join(words[:3]),
        "India trending news photography",
    ]


def create_post_image(prompt, topic):
    key = os.getenv("UNSPLASH_ACCESS_KEY")

    if not key:
        raise RuntimeError("UNSPLASH_ACCESS_KEY is missing.")

    headers = {
        "Authorization": f"Client-ID {key}"
    }

    queries = search_terms(topic)

    for query in queries:
        if not query:
            continue

        try:
            response = requests.get(
                UNSPLASH_API,
                headers=headers,
                params={
                    "query": query,
                    "orientation": "portrait",
                    "per_page": 10,
                    "content_filter": "high"
                },
                timeout=30
            )

            response.raise_for_status()
            photos = response.json().get("results", [])

            for photo in photos:
                image_url = photo.get("urls", {}).get("regular")

                if image_url:
                    print(f"Unsplash image found: {query}")
                    return image_url

        except requests.RequestException as e:
            print(f"Unsplash search failed ({query}): {e}")
            continue

    raise RuntimeError(
        f"No suitable Unsplash image found after fallback searches: {topic}"
    )
