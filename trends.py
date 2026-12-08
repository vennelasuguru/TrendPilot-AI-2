import feedparser
import requests
import re
import html
import time
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
GOOGLE_TRENDS = "https://trends.google.com/trending/rss?geo=IN"
NEWS_FEEDS = [
    "https://news.google.com/rss?hl=en-IN&gl=IN&ceid=IN:en",
    "https://news.google.com/rss/search?q=trending+OR+viral+OR+latest&hl=en-IN&gl=IN&ceid=IN:en",
    "https://www.reddit.com/r/InstagramMarketing/hot.json?limit=20",
]
def make_session():
    retry = Retry(
        total=4,
        connect=4,
        read=4,
        status=4,
        backoff_factor=1.5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
        respect_retry_after_header=True,
    )
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.headers.update({
        "User-Agent": "TrendPilotAI/2.0 (trend discovery)"
    })
    return session
def clean(value):
    return re.sub(
        r"\s+",
        " ",
        html.unescape(re.sub(r"<[^>]+>", "", value or ""))
    ).strip()
def fetch_feed(session, url):
    response = session.get(url, timeout=(10, 30))
    response.raise_for_status()
    return feedparser.parse(response.content)
def discover_trends():
    items = []
    seen = set()
    session = make_session()
    feeds = [
        (GOOGLE_TRENDS, "Google Trends India"),
        (NEWS_FEEDS[0], "Google News India"),
        (NEWS_FEEDS[1], "Google News Trending"),
    ]
    for url, source in feeds:
        try:
            parsed = fetch_feed(session, url)
            if parsed.bozo and not parsed.entries:
                raise RuntimeError(str(parsed.bozo_exception))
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
                    "score": min(98, 75 + len(items) % 20),
                    "category": "Google Trends" if source == "Google Trends India" else "News",
                    "hashtags": [
                        re.sub(r"[^A-Za-z0-9]", "", word)
                        for word in title.split()[:6]
                        if re.sub(r"[^A-Za-z0-9]", "", word)
                    ],
                })
            print(f"{source}: {len(parsed.entries)} entries checked")
        except Exception as exc:
            print(f"Trend source error ({source}): {exc}")
    try:
        response = session.get(
            NEWS_FEEDS[2],
            timeout=(10, 30),
        )
        response.raise_for_status()
        payload = response.json()
        for child in payload.get("data", {}).get("children", []):
            data = child.get("data", {})
            title = clean(data.get("title", ""))
            if not title:
                continue
            key = title.casefold()
            if key in seen:
                continue
            seen.add(key)
            permalink = data.get("permalink", "")
            items.append({
                "topic": title,
                "source": "Reddit InstagramMarketing",
                "url": (
                    "https://www.reddit.com" + permalink
                    if permalink.startswith("/")
                    else ""
                ),
                "score": min(
                    95,
                    50 + int(data.get("score", 0)) // 10,
                ),
                "category": "Instagram Marketing",
                "hashtags": [
                    re.sub(r"[^A-Za-z0-9]", "", word)
                    for word in title.split()[:6]
                    if re.sub(r"[^A-Za-z0-9]", "", word)
                ],
            })
    except Exception as exc:
        print(f"Reddit source error: {exc}")
    print(f"Discovered {len(items)} unique trending topics")
    return items[:150]
