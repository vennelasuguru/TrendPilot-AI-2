
import feedparser
import requests
import re
import html

GOOGLE_TRENDS = "https://trends.google.com/trending/rss?geo=IN"

NEWS_FEEDS = [
    "https://news.google.com/rss?hl=en-IN&gl=IN&ceid=IN:en",
    "https://news.google.com/rss/search?q=trending+OR+viral+OR+latest&hl=en-IN&gl=IN&ceid=IN:en",
    "https://www.reddit.com/r/InstagramMarketing/hot.json?limit=20",
]

def clean(s):
    return re.sub(
        r"\s+",
        " ",
        html.unescape(re.sub(r"<[^>]+>", "", s or ""))
    ).strip()

def discover_trends():
    items = []
    seen = set()

    headers = {
        "User-Agent": "TrendPilotAI/2.0 (trend discovery)"
    }

    feeds = [
        (GOOGLE_TRENDS, "Google Trends India"),
        (NEWS_FEEDS[0], "Google News India"),
        (NEWS_FEEDS[1], "Google News Trending"),
    ]

    for url, source in feeds:
        try:
            parsed = feedparser.parse(url)

            for entry in parsed.entries[:50]:
                title = clean(entry.get("title", ""))

                if not title:
                    continue

                key = title.casefold()

                if key in seen:
                    continue

                seen.add(key)

                items.append({
                    "topic": title,
                    "source": source,
                    "url": entry.get("link", ""),
                    "score": min(98, 75 + len(items) % 20)
                })

        except Exception as e:
            print(f"Trend source error ({source}): {e}")

    try:
        response = requests.get(
            NEWS_FEEDS[2],
            headers=headers,
            timeout=12
        )
        response.raise_for_status()

        for child in response.json().get("data", {}).get("children", []):
            data = child.get("data", {})
            title = clean(data.get("title", ""))

            if not title:
                continue

            key = title.casefold()

            if key in seen:
                continue

            seen.add(key)

            items.append({
                "topic": title,
                "source": "Reddit InstagramMarketing",
                "url": "https://reddit.com" + data.get("permalink", ""),
                "score": min(
                    95,
                    50 + int(data.get("score", 0)) // 10
                )
            })

    except Exception as e:
        print(f"Reddit source error: {e}")

    print(f"Discovered {len(items)} unique trending topics")

    return items[:150]
