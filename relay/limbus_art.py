from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any


HTTP_URL_RE = re.compile(r"https?://", re.I)
# Auto-inserted by X for photo/video attachments — must NOT block Tuesday art.
TWITTER_MEDIA_URL_RE = re.compile(
    r"https?://(?:"
    r"t\.co/\w+"
    r"|pic\.(?:twitter|x)\.com/\w+"
    r"|(?:www\.)?(?:twitter|x)\.com/[^/\s]+/status/\d+/(?:photo|video)/\d+"
    r"|pbs\.twimg\.com/\S+"
    r"|video\.twimg\.com/\S+"
    r")",
    re.I,
)
KST = timezone(timedelta(hours=9))


def post_photo_urls(post: dict[str, Any]) -> list[str]:
    """Ordered photo URLs from an FxTwitter-like post."""
    media = post.get("media") or {}
    photos = media.get("photos") or []
    out: list[str] = []
    seen: set[str] = set()
    for photo in photos:
        if not isinstance(photo, dict):
            continue
        url = str(photo.get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        out.append(url)
    if out:
        return out
    for item in media.get("all") or []:
        if not isinstance(item, dict) or item.get("type") not in {None, "photo"}:
            continue
        url = str(item.get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        out.append(url)
    return out


def post_text_blob(post: dict[str, Any], *, include_media_facets: bool = True) -> str:
    parts = [str(post.get("text") or "")]
    card = post.get("card") or {}
    if isinstance(card, dict):
        parts.extend(
            [
                str(card.get("url") or ""),
                str(card.get("title") or ""),
                str(card.get("description") or ""),
            ]
        )
    raw = post.get("raw_text") or {}
    if isinstance(raw, dict):
        parts.append(str(raw.get("text") or ""))
        for facet in raw.get("facets") or []:
            if not isinstance(facet, dict):
                continue
            if not include_media_facets and facet.get("type") == "media":
                continue
            parts.append(str(facet.get("replacement") or ""))
            parts.append(str(facet.get("original") or ""))
    return "\n".join(parts)


def created_at_kst(post: dict[str, Any]) -> datetime | None:
    created = post.get("created_at")
    if not created:
        return None
    try:
        dt = parsedate_to_datetime(str(created))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(KST)


def is_tuesday_kst(post: dict[str, Any]) -> bool:
    dt = created_at_kst(post)
    return bool(dt and dt.weekday() == 1)  # Monday=0 … Tuesday=1


def has_http_links(post: dict[str, Any]) -> bool:
    """True if tweet has external http(s) links (Steam/YouTube/etc), not X media t.co."""
    blob = post_text_blob(post, include_media_facets=False)
    cleaned = TWITTER_MEDIA_URL_RE.sub(" ", blob)
    return bool(HTTP_URL_RE.search(cleaned))


def is_tuesday_photo_album_post(post: dict[str, Any]) -> bool:
    """
    Limbus Tuesday art drop heuristic:
    1) Tuesday (KST)
    2) has photos
    3) no Steam / any http(s) links in text/card
    """
    if not is_tuesday_kst(post):
        return False
    if not post_photo_urls(post):
        return False
    if has_http_links(post):
        return False
    return True
