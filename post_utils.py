import re


_HASHTAG_PATTERN = re.compile(r"(?<![\w#])#([\w]+)", re.UNICODE)


def normalize_hashtags(hashtags):
    if not isinstance(hashtags, (list, tuple, set)):
        return []
    normalized = []
    seen = set()
    for hashtag in hashtags or []:
        tag = str(hashtag).strip().lstrip("#").strip()
        if not tag or not re.fullmatch(r"[\w]+", tag, re.UNICODE):
            continue
        key = tag.casefold()
        if key not in seen:
            seen.add(key)
            normalized.append(tag)
    return normalized


def hashtags_in_caption(caption):
    return {
        match.group(1).casefold()
        for match in _HASHTAG_PATTERN.finditer(caption or "")
    }


def deduplicate_caption_hashtags(caption):
    seen = set()

    def keep_first(match):
        key = match.group(1).casefold()
        if key in seen:
            return ""
        seen.add(key)
        return match.group(0)

    cleaned = _HASHTAG_PATTERN.sub(keep_first, caption or "")
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return re.sub(r"\s+([,.;:!?])", r"\1", cleaned).strip()


def caption_with_hashtags(caption, hashtags):
    caption = deduplicate_caption_hashtags(caption)
    included = hashtags_in_caption(caption)
    missing = [
        f"#{tag}"
        for tag in normalize_hashtags(hashtags)
        if tag.casefold() not in included
    ]
    return "\n\n".join(part for part in (caption, " ".join(missing)) if part)
