import feedparser
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
import re
import html
import time
import ipaddress
from difflib import SequenceMatcher
from urllib.parse import quote_plus, urlsplit
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
GOOGLE_TRENDS = "https://trends.google.com/trending/rss?geo=IN"
NEWS_SEARCHES = (
    ("Artificial intelligence", 'AI OR "artificial intelligence" OR "machine learning" OR ChatGPT OR Gemini OR Claude'),
    ("AI development tools", 'Cursor OR "GitHub Copilot" OR "AI coding" OR "AI agents" OR "Claude Code" OR "ChatGPT coding" OR "Claude coding"'),
    ("Programming", 'Python OR JavaScript OR TypeScript OR "C++" OR Golang OR Rust OR Java'),
    ("Web development", 'React OR Angular OR "Next.js" OR "Node.js" OR Django OR "Spring Boot"'),
    ("Cloud computing", 'AWS OR Azure OR "Google Cloud" OR "cloud computing"'),
    ("DevOps", 'Docker OR Kubernetes OR Jenkins OR "CI/CD" OR Terraform'),
    ("Databases", 'MySQL OR PostgreSQL OR MongoDB OR Redis'),
    ("Cybersecurity", 'OWASP OR "application security" OR "software vulnerability" OR "software vulnerabilities"'),
    ("Robotics", 'robotics OR humanoid robots OR "industrial robots"'),
    ("Semiconductors", 'semiconductors OR chipmakers OR "chip fabrication" OR "semiconductor industry"'),
    ("Tech startups", '"technology startup" OR "tech startup" OR "AI startup" OR "software startup"'),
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

# Trends are deliberately limited to the technology subjects requested by the
# user. Broad non-technology categories are rejected before allowlist matching.
_NON_TECH_TOPIC = re.compile(
    r"\b(?:politic(?:s|al)?|election|campaign|parliament|senate|congress|"
    r"politician|candidate|ballot|voting|vote|president|prime minister|government|minister|"
    r"movie|film|celebrity|actor|actress|singer|album|concert|music|entertainment|"
    r"television|TV series|reality show|video games?|gaming|streaming show|"
    r"sports?|cricket|football|soccer|basketball|tennis|golf|match|"
    r"tournament|championship|olympics|ipl|nba|fashion|beauty|recipe|"
    r"cooking|restaurant|travel|tourism|horoscope|zodiac|wedding|"
    r"relationship|lifestyle|wellness|weight loss|real estate|weather|"
    r"fitness|yoga|skincare|makeup|home decor|dating|holiday|vacation|diet)\b",
    re.IGNORECASE,
)

_TOPIC_CATEGORIES = (
    ("AI in software development", r"\b(?:Cursor(?: AI| editor)?|GitHub Copilot|Claude Code|AI coding assistants?|AI agents?)\b|\b(?:ChatGPT|Claude)\b.*\b(?:coding|code|developer|programming|software)\b|\b(?:coding|code|developer|programming|software)\b.*\b(?:ChatGPT|Claude)\b"),
    ("Artificial intelligence", r"\b(?:artificial intelligence|generative AI|GenAI|AI model|AI system|AI startup|AI chip|AI research|AI agent|large language models?|LLMs?)\b|\bAI\b"),
    ("Machine learning", r"\b(?:machine learning|deep learning|neural networks?|ML models?)\b"),
    ("ChatGPT", r"\b(?:ChatGPT|GPT[- ]?[345]\b|OpenAI o[1-9])\b"),
    ("Gemini", r"\b(?:Google Gemini|Gemini AI|Gemini model|Gemini assistant|Gemini)\b"),
    ("Claude", r"\b(?:Claude(?: Code| AI| model| Sonnet| Opus| assistant)?|Anthropic)\b"),
    ("Programming languages", r"\b(?:Python|JavaScript|TypeScript|Java|Rust|Kotlin|Golang)\b|(?<!\w)C\+\+(?![A-Za-z])|\bGo\s+(?:language|programming|\d+\.\d+)\b"),
    ("Software development", r"\b(?:software development|software engineering|software release|software update|programming|coding|open.source software|SaaS)\b"),
    ("Mobile development", r"\b(?:Flutter|React Native|Android(?: development| developers?| SDK| platform)|Kotlin)\b"),
    ("Web development", r"\b(?:React\.js|React framework|Angular|Next\.js|Node\.js|Django|Spring Boot)\b|\bReact\b(?!\s+to\b).*\b(?:JavaScript|web|framework|frontend|front-end|component|developer|\d+)\b|\b(?:JavaScript|web|framework|frontend|front-end|component|developer)\b.*\bReact\b|\bReact\b(?!\s+to\b)"),
    ("Cloud computing", r"\b(?:AWS|Amazon Web Services|Microsoft Azure|Azure|Google Cloud|cloud computing|cloud platform)\b"),
    ("DevOps", r"\b(?:Docker|Kubernetes|Jenkins|CI/CD|Terraform|DevOps|cloud.native)\b"),
    ("Databases", r"\b(?:PostgreSQL|MySQL|MongoDB|Redis|database software|database platform)\b"),
    ("Software testing", r"\b(?:Selenium|Playwright|Cypress|automation testing|software testing)\b"),
    ("Software architecture", r"\b(?:microservices|REST APIs?|GraphQL|system design|API architecture)\b"),
    ("Cybersecurity", r"\b(?:cybersecurity|cyber security|application security|OWASP|software vulnerabilities|software vulnerability|ransomware|malware|phishing|data breach|zero.day|cyberattack|infosec)\b"),
    ("Robotics", r"\b(?:robotics|robots?|humanoid robot|industrial robot|robotic systems?)\b"),
    ("Semiconductors", r"\b(?:semiconductors?|chip fabrication|chipmakers?|chip foundr(?:y|ies)|silicon wafers?|semiconductor industry|semiconductor startup)\b"),
    ("Tech startups", r"\b(?:(?:technology|tech|software|AI|robotics|semiconductor) startups?|startups?\b.{0,45}\b(?:technology|software|AI|robotics|semiconductor))\b"),
    ("IT industry updates", r"\b(?:enterprise software|engineering innovations?|software (?:company )?product launches?)\b|\b(?:Microsoft|Google|Amazon|OpenAI|GitHub|Atlassian|JetBrains|Oracle)\b.*\b(?:developer|software|cloud|API|enterprise|coding|engineering|database|security)\b"),
)


def topic_category(topic):
    """Return an allowed technology category, rejecting unrelated story topics."""
    title = clean(topic)
    if not title or _NON_TECH_TOPIC.search(title):
        return None
    if re.search(r"\b(?:chatgpt|gemini|claude)\b.*\b(?:popular|celebrity|student craze|horoscope)\b", title, re.I):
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
        link = str(row.get("url") or "").strip()
        if category and (not link or valid_article_url(link)):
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
    if overlap >= 0.72:
        return True
    matcher = SequenceMatcher(
        None,
        " ".join(sorted(first_tokens)),
        " ".join(sorted(second_tokens)),
    )
    if matcher.quick_ratio() < 0.82:
        return False
    return matcher.ratio() >= 0.82


def diversify_topics(items, limit=150):
    unique = []
    seen_urls = set()
    for item in items:
        url = str(item.get("url") or "").strip().casefold()
        duplicate_index = next(
            (
                index for index, previous in enumerate(unique)
                if (url and url == str(previous.get("url") or "").strip().casefold())
                or _topics_are_similar(item["topic"], previous["topic"])
            ),
            None,
        )
        if duplicate_index is not None:
            existing = unique[duplicate_index]
            if item.get("popularity") is not None and existing.get("popularity") is None:
                unique[duplicate_index] = item
            continue
        unique.append(item)
        if url:
            seen_urls.add(url)

    categories = [
        "Artificial intelligence",
        "Machine learning",
        "ChatGPT",
        "Gemini",
        "Claude",
        "AI in software development",
        "Software development",
        "Programming languages",
        "Web development",
        "Cloud computing",
        "DevOps",
        "Databases",
        "Software testing",
        "Software architecture",
        "Databases",
        "Cybersecurity",
        "Robotics",
        "Semiconductors",
        "Tech startups",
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
        total=2,
        connect=2,
        read=2,
        status=2,
        backoff_factor=0.5,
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


def valid_article_url(value):
    """Only retain absolute web article links suitable for source attribution."""
    try:
        parsed = urlsplit(str(value or "").strip())
        hostname = (parsed.hostname or "").casefold().rstrip(".")
        port = parsed.port
        if (parsed.scheme.casefold() not in ("http", "https") or not hostname
                or parsed.username or parsed.password
                or hostname == "localhost" or hostname.endswith(".local")):
            return False
        try:
            if not ipaddress.ip_address(hostname).is_global:
                return False
        except ValueError:
            if "." not in hostname:
                return False
        return port is None or 1 <= port <= 65535
    except ValueError:
        return False


def fetch_feed(session, url):
    response = session.get(url, timeout=(5, 10))
    response.raise_for_status()
    return feedparser.parse(response.content)
def discover_trends():
    items = []
    successful_feeds = 0
    failed_feeds = 0
    feeds = [(GOOGLE_TRENDS, "Google Trends India"), *NEWS_FEEDS]
    def process_feed(feed):
        url, source = feed
        parsed = fetch_feed(make_session(), url)
        if parsed.bozo and not parsed.entries:
            raise RuntimeError(str(parsed.bozo_exception))
        results = []
        for entry in parsed.entries[:50]:
            title = clean(entry.get("title", ""))
            category = topic_category(title)
            article_url = str(entry.get("link") or "").strip()
            if not category or not valid_article_url(article_url):
                continue
            popularity = _popularity_value(entry) if source == "Google Trends India" else None
            results.append({
                "topic": title,
                "summary": clean(entry.get("summary") or entry.get("description") or "")[:4000],
                "display_title": display_title(title),
                "source": source,
                "url": article_url,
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
        return source, results
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = {executor.submit(process_feed, feed): feed for feed in feeds}
        for future in as_completed(futures):
            source = futures[future][1]
            try:
                source, results = future.result()
                items.extend(results)
                successful_feeds += 1
                print(f"{source}: {len(results)} technology topics collected")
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
