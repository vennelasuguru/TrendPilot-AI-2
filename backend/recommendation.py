import hashlib
import math
import re
from collections import Counter


_METRIC_FIELDS = (
    "reach",
    "impressions",
    "views",
    "total_interactions",
    "likes",
    "comments",
    "shares",
    "saved",
)


def _number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
        return value
    return None


def analyze_performance(posts, source):
    """Summarize only observed Instagram metrics; never fill missing values."""
    records = []
    metric_counts = Counter()
    for post in posts:
        record = {
            "topic": str(post.get("topic") or "").strip(),
            "category": str(post.get("category") or "").strip(),
            "format": str(post.get("format") or "").strip(),
            "hashtags": post.get("hashtags") or [],
            "engagement_rate": None,
        }
        for field in _METRIC_FIELDS:
            value = _number(post.get(field))
            record[field] = value
            if value is not None:
                metric_counts[field] += 1
        if record["topic"] or any(record[field] is not None for field in _METRIC_FIELDS):
            reach = record["reach"]
            interactions = record["total_interactions"]
            if interactions is None and all(
                record[field] is not None
                for field in ("likes", "comments", "shares", "saved")
            ):
                interactions = sum(
                    record[field]
                    for field in ("likes", "comments", "shares", "saved")
                )
            if reach and interactions is not None:
                record["engagement_rate"] = interactions / reach
            records.append(record)

    available = [field for field in _METRIC_FIELDS if metric_counts[field]]
    measured = [
        record for record in records
        if any(record[field] is not None for field in _METRIC_FIELDS)
    ]
    if not measured:
        return {
            "source": source,
            "sample_size": len(records),
            "metrics_available": [],
            "patterns": {},
            "has_performance_data": False,
        }

    exposure_fields = [
        field
        for field in ("reach", "views", "impressions")
        if any(record[field] is not None for record in measured)
    ]
    engagement_fields = [
        field
        for field in ("engagement_rate", "total_interactions")
        if any(record[field] is not None for record in measured)
    ]
    if "total_interactions" not in engagement_fields:
        engagement_fields.extend(
            field
            for field in ("likes", "comments", "shares", "saved")
            if any(record[field] is not None for record in measured)
        )

    metric_scores = {id(record): {} for record in measured}
    for field in exposure_fields + engagement_fields:
        values = [
            record[field]
            for record in measured
            if record[field] is not None
        ]
        for record in measured:
            value = record[field]
            if value is not None:
                metric_scores[id(record)][field] = sum(
                    other <= value for other in values
                ) / len(values)

    def average_score(record, fields):
        scores = [
            metric_scores[id(record)][field]
            for field in fields
            if field in metric_scores[id(record)]
        ]
        return sum(scores) / len(scores) if scores else None

    def performance_score(record):
        exposure = average_score(record, exposure_fields)
        engagement = average_score(record, engagement_fields)
        if exposure is None:
            return engagement if engagement is not None else 0
        if engagement is None:
            return exposure
        return exposure * 0.8 + engagement * 0.2

    ranked = sorted(
        measured,
        key=lambda record: performance_score(record),
        reverse=True,
    )

    def distinct(values, limit=5):
        result = []
        seen = set()
        for value in values:
            label = str(value or "").strip()
            key = label.casefold()
            if label and key not in seen:
                seen.add(key)
                result.append(label)
            if len(result) >= limit:
                break
        return result

    def ranked_labels(field):
        groups = {}
        for record in measured:
            label = str(record.get(field) or "").strip()
            key = label.casefold()
            if not key:
                continue
            group = groups.setdefault(key, {"label": label, "scores": []})
            group["scores"].append(performance_score(record))
        ordered = sorted(
            groups.values(),
            key=lambda group: (
                sum(group["scores"]) / len(group["scores"]),
                len(group["scores"]),
            ),
            reverse=True,
        )
        return [group["label"] for group in ordered[:5]]

    top = ranked[: min(5, len(ranked))]
    tags = []
    for post in top:
        if isinstance(post["hashtags"], list):
            tags.extend(post["hashtags"])

    return {
        "source": source,
        "sample_size": len(measured),
        "metrics_available": available,
        "derived_metrics_available": (
            ["engagement_rate"]
            if any(record["engagement_rate"] is not None for record in measured)
            else []
        ),
        "patterns": {
            "topics": ranked_labels("topic"),
            "categories": ranked_labels("category"),
            "formats": distinct(post["format"] for post in top),
            "hashtags": distinct(tags),
        },
        "has_performance_data": True,
    }


def prompt_context(analysis):
    patterns = analysis.get("patterns") or {}
    if not analysis.get("has_performance_data"):
        return (
            "No usable Instagram performance metrics were available. "
            "Use the supplied trend and general content quality only; do not "
            "claim that any topic or format performed well."
        )

    lines = [
        "Local analysis of actual Instagram Insights from "
        f"{analysis.get('sample_size', 0)} published posts.",
        "Metrics actually returned: "
        + ", ".join(analysis.get("metrics_available") or []),
        "Patterns among stronger observed posts, ranked primarily by available "
        "reach and views and supplemented only by returned impressions or "
        "engagement (not guarantees):",
    ]
    if "engagement_rate" in analysis.get("derived_metrics_available", []):
        lines.append(
            "A derived engagement rate is used only when both Instagram reach "
            "and interactions are available for the same post."
        )
    for name in ("topics", "categories", "formats", "hashtags"):
        values = patterns.get(name) or []
        if values:
            lines.append(f"- {name}: {', '.join(values)}")
    lines.append(
        "These are qualitative patterns, not predicted or actual reach figures. "
        "Do not invent or repeat performance numbers."
    )
    return "\n".join(lines)


def rank_trends(trends, excluded_topics=()):
    excluded = {
        str(topic or "").strip().casefold()
        for topic in excluded_topics
        if str(topic or "").strip()
    }
    candidates = []
    seen = set(excluded)
    for trend in sorted(
        trends,
        key=lambda item: (
            str(item.get("discovered_at") or ""),
            int(item.get("id") or 0),
        ),
        reverse=True,
    ):
        topic = str(trend.get("topic") or "").strip()
        key = topic.casefold()
        if not topic or key in seen:
            continue
        seen.add(key)
        candidates.append(trend)
    return candidates


def topic_key(topic):
    normalized = re.sub(r"\s+", " ", str(topic or "").strip().casefold())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
