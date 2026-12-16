import feedparser
import requests
import re
import html
import time
from difflib import SequenceMatcher
from urllib.parse import quote_plus
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
GOOGLE_TRENDS = "https://trends.google.com/trending/rss?geo=IN"
NEWS_SEARCHES = (
    ("AI development tools", 'Cursor OR "GitHub Copilot" OR "AI coding" OR "AI agents" OR "Claude Code" OR "ChatGPT coding" OR "Claude coding"'),
    ("Programming", 'Python OR JavaScript OR TypeScript OR "C++" OR Golang OR Rust OR Java'),
    ("Web development", 'React OR Angular OR "Next.js" OR "Node.js" OR Django OR "Spring Boot"'),
    ("Cloud computing", 'AWS OR Azure OR "Google Cloud" OR "cloud computing"'),
    ("DevOps", 'Docker OR Kubernetes OR Jenkins OR "CI/CD" OR Terraform'),
    ("Databases", 'MySQL OR PostgreSQL OR MongoDB OR Redis'),
    ("Cybersecurity", 'OWASP OR "application security" OR "software vulnerability" OR "software vulnerabilities"'),
    ("IT industry updates", '"software engineering" OR "developer tools" OR "enterprise software" OR "engineering innovation"'),
)
NEWS_FEEDS = [
    (
        "https://news.google.com/rss/search?q="
        + quote_plus(query)
        + "&hl=en-IN&gl=IN&ceid=IN:en",
        f"Google News {group}",
    )
    for group, query in NEWS_SEARCHES
]

# A headline must name a software/IT technology or describe software work.
# Generic mentions of AI, major technology companies, or product launches alone
# do not qualify.
_TOPIC_CATEGORIES = (
    ("Programming languages", r"\b(?:Python|JavaScript|TypeScript|Java|Rust|Kotlin|Golang)\b|(?<!\w)C\+\+(?![A-Za-z])|\bGo\s+(?:language|programming|\d+\.\d+)\b"),
    ("Mobile development", r"\b(?:Flutter|React Native|Android(?: development| developers?| SDK| platform)|Kotlin)\b"),
    ("Web development", r"\b(?:React\.js|React framework|Angular|Next\.js|Node\.js|Django|Spring Boot)\b|\bReact\b(?!\s+to\b).*\b(?:JavaScript|web|framework|frontend|front-end|component|developer|\d+)\b|\b(?:JavaScript|web|framework|frontend|front-end|component|developer)\b.*\bReact\b|\bReact\b(?!\s+to\b)"),
    ("AI in software development", r"\b(?:Cursor(?: AI| editor)?|GitHub Copilot|Claude Code|AI coding assistants?|AI agents?)\b|\b(?:ChatGPT|Claude)\b.*\b(?:coding|code|developer|programming|software)\b|\b(?:coding|code|developer|programming|software)\b.*\b(?:ChatGPT|Claude)\b"),
    ("Cloud computing", r"\b(?:AWS|Amazon Web Services|Microsoft Azure|Azure|Google Cloud|cloud computing)\b"),
    ("DevOps", r"\b(?:Docker|Kubernetes|Jenkins|CI/CD|Terraform|DevOps)\b"),
    ("Databases", r"\b(?:MySQL|PostgreSQL|MongoDB|Redis)\b"),
    ("Software testing", r"\b(?:Selenium|Playwright|Cypress|automation testing|software testing)\b"),
    ("Cybersecurity", r"\b(?:application security|OWASP|software vulnerabilities|software vulnerability|cybersecurity)\b"),
    ("Software architecture", r"\b(?:microservices|REST APIs?|GraphQL|system design)\b"),
    ("IT industry updates", r"\b(?:software engineering|software development|developer tools?|enterprise software|engineering innovations?|software (?:company )?product launches?)\b|\b(?:Microsoft|Google|Amazon|OpenAI|GitHub|Atlassian|JetBrains|Oracle)\b.*\b(?:developer|software|cloud|API|enterprise|coding|engineering|database|security)\b"),
)


def topic_category(topic):
    """Return the allowed software/IT category for a relevant headline."""
    title = clean(topic)
    if not title:
        return None
    for category, pattern in _TOPIC_CATEGORIES:
        if re.search(pattern, title, flags=re.IGNORECASE):
            return category
    return None


def is_software_it_topic(topic):
    return topic_category(topic) is not None


def filter_software_it_topics(topics):
    """Filter topic dictionaries/rows without changing their stored data."""
    filtered = []
    for item in topics:
        row = dict(item)
        category = topic_category(row.get("topic", ""))
        if category:
            row["category"] = category
            filtered.append(row)
    return filtered


def display_title(headline, max_length=76):
    """Create a compact display title while leaving the source headline intact."""
    title = clean(headline)
    if len(title) <= max_length:
        return title
    for separator in (" — ", " – ", " | ", ": "):
        lead = title.split(separator, 1)[0].strip()
        if 24 <= len(lead) <= max_length:
            return lead
    shortened = title[: max_length - 1].rsplit(" ", 1)[0].rstrip(" ,:;-")
    return shortened + "…"


def _popularity_value(entry):
    """Parse Google's reported approximate traffic; never synthesize a value."""
    raw = entry.get("ht_approx_traffic") or entry.get("approx_traffic")
    if not raw:
        return None
    match = re.search(r"([\d,.]+)\s*([KMB])?\+?", str(raw), re.IGNORECASE)
    if not match:
        return None
    try:
        value = float(match.group(1).replace(",", ""))
    except ValueError:
        return None
    multiplier = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}
    value *= multiplier.get((match.group(2) or "").upper(), 1)
    return int(value) if value >= 100 else None


_SIMILARITY_STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "by", "for", "from", "in",
    "is", "its", "of", "on", "the", "to", "with", "new", "update",
    "updates", "launch", "launches", "announces", "announced", "adds",
    "added", "introduces", "introducing", "now", "will",
}


def _topic_tokens(topic):
    return {
        token for token in re.findall(r"[a-z0-9]+", clean(topic).casefold())
        if token not in _SIMILARITY_STOP_WORDS
    }


def _topics_are_similar(first, second):
    first_tokens = _topic_tokens(first)
    second_tokens = _topic_tokens(second)
    if not first_tokens or not second_tokens:
        return False
    overlap = len(first_tokens & second_tokens) / len(first_tokens | second_tokens)
    sequence = SequenceMatcher(
        None,
        " ".join(sorted(first_tokens)),
        " ".join(sorted(second_tokens)),
    ).ratio()
    return overlap >= 0.72 or sequence >= 0.82


def diversify_topics(items, limit=150):
    unique = []
    seen_urls = set()
    for item in items:
        url = str(item.get("url") or "").strip().casefold()
        if url and url in seen_urls:
            continue
        if any(_topics_are_similar(item["topic"], previous["topic"]) for previous in unique):
            continue
        unique.append(item)
        if url:
            seen_urls.add(url)

    categories = [
        "AI in software development",
        "Programming languages",
        "Web development",
        "Cloud computing",
        "DevOps",
        "Databases",
        "Cybersecurity",
        "IT industry updates",
        "Software testing",
        "Mobile development",
        "Software architecture",
    ]
    buckets = {
        category: [item for item in unique if item["category"] == category]
        for category in categories
    }
    diversified = []
    index = 0
    while len(diversified) < limit:
        added = False
        for category in categories:
            if index < len(buckets[category]):
                diversified.append(buckets[category][index])
                added = True
                if len(diversified) >= limit:
                    break
        if not added:
            break
        index += 1
    return diversified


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
    successful_feeds = 0
    failed_feeds = 0
    session = make_session()
    feeds = [
        (GOOGLE_TRENDS, "Google Trends India"),
        *NEWS_FEEDS,
    ]
    for url, source in feeds:
        try:
            parsed = fetch_feed(session, url)
            if parsed.bozo and not parsed.entries:
                raise RuntimeError(str(parsed.bozo_exception))
            successful_feeds += 1
            for entry in parsed.entries[:50]:
                title = clean(entry.get("title", ""))
                category = topic_category(title)
                if not category:
                    continue
                popularity = _popularity_value(entry) if source == "Google Trends India" else None
                items.append({
                    "topic": title,
                    "summary": clean(entry.get("summary") or entry.get("description") or "")[:4000],
                    "display_title": display_title(title),
                    "source": source,
                    "url": entry.get("link", ""),
                    "score": popularity,
                    "popularity": popularity,
                    "popularity_source": "Google Trends reported approximate traffic" if popularity is not None else None,
                    "category": category,
                    "hashtags": [
                        re.sub(r"[^A-Za-z0-9]", "", word)
                        for word in title.split()[:6]
                        if re.sub(r"[^A-Za-z0-9]", "", word)
                    ],
                })
            print(f"{source}: {len(parsed.entries)} entries checked")
        except Exception as exc:
            failed_feeds += 1
            print(f"Trend source error ({source}): {exc}")
    if not successful_feeds:
        raise RuntimeError(
            f"All {failed_feeds} trend feeds failed. Check network access and retry."
        )
    diversified = diversify_topics(items)
    print(f"Discovered {len(diversified)} unique software and IT trending topics")
    return diversified
