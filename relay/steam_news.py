from __future__ import annotations

import html as html_lib
import json
import re
from typing import Any
from urllib.parse import urlparse, urlunparse

from .http_util import fetch


STEAM_URL_RE = re.compile(
    r"https?://(?:store\.steampowered\.com/news/app/(\d+)/view/(\d+)"
    r"|steamcommunity\.com/(?:app|games)/(\d+)/announcements/detail/(\d+)"
    r"|steamcommunity\.com/gid/\d+/announcements/detail/(\d+))",
    re.I,
)
BBCODE_IMG_RE = re.compile(
    r"\[img\]\s*(\{STEAM_CLAN_(?:LOC_)?IMAGE\}/[^\s\[\]]+|https?://[^\s\[\]]+)\s*\[/img\]",
    re.I,
)
# Store news hub embeds announcement_body as HTML-entity-encoded JSON.
ANNOUNCEMENT_BODY_RE = re.compile(
    r'"announcement_body"\s*:\s*\{.*?"gid"\s*:\s*"(\d+)".*?'
    r'"headline"\s*:\s*"((?:\\.|[^"\\])*)".*?'
    r'"body"\s*:\s*"((?:\\.|[^"\\])*)"',
    re.S,
)
TITLE_TAG_RE = re.compile(r"<title>(.*?)</title>", re.I | re.S)

CLAN_IMAGE_BASES = (
    "https://clan.akamai.steamstatic.com/images/",
    "https://clan.fastly.steamstatic.com/images/",
)

STEAM_COOKIE = "birthtime=0; mature_content=1; wants_mature_content=1; Steam_Language=english"


def extract_steam_news_links(post: dict[str, Any]) -> list[dict[str, str]]:
    """Find Steam news/announcement links in a tweet-like post."""
    blob_parts = [
        str(post.get("text") or ""),
        str(post.get("url") or ""),
    ]
    card = post.get("card") or {}
    if isinstance(card, dict):
        blob_parts.extend(
            [
                str(card.get("url") or ""),
                str(card.get("title") or ""),
                str(card.get("description") or ""),
            ]
        )
    raw = post.get("raw_text") or {}
    if isinstance(raw, dict):
        blob_parts.append(str(raw.get("text") or ""))
        for facet in raw.get("facets") or []:
            if isinstance(facet, dict):
                blob_parts.append(str(facet.get("replacement") or ""))
                blob_parts.append(str(facet.get("original") or ""))
    blob = "\n".join(blob_parts)

    found: list[dict[str, str]] = []
    seen: set[str] = set()
    for m in STEAM_URL_RE.finditer(blob):
        appid = m.group(1) or m.group(3) or ""
        ann_id = m.group(2) or m.group(4) or m.group(5) or ""
        if not ann_id:
            continue
        key = f"{appid}:{ann_id}"
        if key in seen:
            continue
        seen.add(key)
        url = m.group(0)
        found.append({"appid": appid, "announcement_id": ann_id, "url": url})
    return found


def fetch_steam_news_images(
    *,
    appid: str,
    announcement_id: str,
    source_url: str | None = None,
) -> dict[str, Any] | None:
    """
    Fetch English Steam news images for one announcement, in document order.

    Primary: store news page JSON (`announcement_body`) for the exact id.
    Fallback: ISteamNews item with the same gid / exact title.
    Returns None when the announcement has no images (caller skips webhook).
    """
    canonical = _canonical_announcement_url(appid, announcement_id, source_url)

    store = _fetch_store_announcement(appid, announcement_id)
    title = store.get("title") if store else None
    images = list(store.get("images") or []) if store else []

    # Store page parsed: trust it. Text-only notices must not fall through to
    # unrelated richly-illustrated news from the API/community feed.
    if store is not None:
        images = _dedupe_preserve(images)
        if not images:
            return None
        return {
            "title": title or "Steam news",
            "url": canonical,
            "images": images,
            "appid": appid,
            "announcement_id": announcement_id,
        }

    if appid:
        api_images, api_title, _ = _fetch_news_api_images(
            appid,
            announcement_id=announcement_id,
            prefer_title=title,
        )
        if api_images:
            images = api_images
            if api_title:
                title = api_title

    images = _dedupe_preserve(images)
    if not images:
        return None

    return {
        "title": title or "Steam news",
        "url": canonical,
        "images": images,
        "appid": appid,
        "announcement_id": announcement_id,
    }


def fetch_images_from_steam_url(url: str) -> dict[str, Any] | None:
    parsed = extract_steam_news_links({"text": url})
    if not parsed:
        # Accept bare store/community URLs even if regex groups incomplete.
        m = re.search(r"/news/app/(\d+)/view/(\d+)", url)
        if m:
            parsed = [{"appid": m.group(1), "announcement_id": m.group(2), "url": url}]
        else:
            m = re.search(r"/announcements/detail/(\d+)", url)
            if not m:
                return None
            app_m = re.search(r"/(?:app|games)/(\d+)/", url)
            parsed = [
                {
                    "appid": app_m.group(1) if app_m else "",
                    "announcement_id": m.group(1),
                    "url": url,
                }
            ]
    link = parsed[0]
    return fetch_steam_news_images(
        appid=link.get("appid") or "",
        announcement_id=link["announcement_id"],
        source_url=link.get("url") or url,
    )


def _canonical_announcement_url(
    appid: str,
    announcement_id: str,
    source_url: str | None,
) -> str:
    """Stable announcement URL without language query (?l= breaks some clients)."""
    if appid and announcement_id:
        return f"https://store.steampowered.com/news/app/{appid}/view/{announcement_id}"
    if source_url:
        return _strip_query(source_url)
    if announcement_id:
        return f"https://steamcommunity.com/announcements/detail/{announcement_id}"
    return _strip_query(source_url or "")


def _strip_query(url: str) -> str:
    if not url:
        return url
    parts = urlparse(url)
    return urlunparse((parts.scheme, parts.netloc, parts.path, "", "", ""))


def _fetch_store_announcement(appid: str, announcement_id: str) -> dict[str, Any] | None:
    """
    Parse the store news hub page for this exact announcement id.

    Community /announcements/detail HTML is a multi-card feed and must not be
    used: the first card is often an unrelated newer post with images.
    Returns a dict (possibly images=[]) when the page is for this announcement,
    or None when the page cannot be parsed.
    """
    if not appid or not announcement_id:
        return None
    url = f"https://store.steampowered.com/news/app/{appid}/view/{announcement_id}"
    try:
        status, body, _ = fetch(
            url,
            timeout=30.0,
            headers={
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-US,en;q=0.9",
                "Cookie": STEAM_COOKIE,
            },
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[steam] store fetch failed {url}: {exc}")
        return None
    if status != 200 or not body:
        return None

    raw = body.decode("utf-8", errors="replace")
    decoded = _decode_store_html(raw)
    parsed = _parse_announcement_body(decoded)
    if not parsed:
        # Page may still be the right announcement (title only) without embed.
        title = _title_from_html(decoded) or _title_from_html(raw)
        if not title:
            return None
        return {"title": title, "images": [], "gid": None}

    gid = str(parsed.get("gid") or "")
    # Store view ids and announcement_body.gid sometimes differ by 1.
    if gid and not _ids_compatible(announcement_id, gid):
        print(
            f"[steam] store page gid mismatch for {announcement_id}: got {gid}, ignore"
        )
        return None

    body_text = str(parsed.get("body") or "")
    images = [_normalize_clan_url(u) for u in _bbcode_images(body_text)]
    title = str(parsed.get("headline") or "").strip() or _title_from_html(decoded)
    return {"title": title, "images": images, "gid": gid or None}


def _decode_store_html(raw: str) -> str:
    """Undo HTML entity encoding used inside Steam's embedded JSON."""
    text = raw.replace("&quot;", '"').replace("\\/", "/")
    text = html_lib.unescape(text)
    if "&quot;" in text:
        text = html_lib.unescape(text.replace("&quot;", '"'))
    return text


def _parse_announcement_body(decoded_html: str) -> dict[str, str] | None:
    m = ANNOUNCEMENT_BODY_RE.search(decoded_html)
    if not m:
        return None
    gid, headline, body = m.group(1), m.group(2), m.group(3)
    try:
        headline = bytes(headline, "utf-8").decode("unicode_escape")
    except Exception:  # noqa: BLE001
        pass
    try:
        body = bytes(body, "utf-8").decode("unicode_escape")
    except Exception:  # noqa: BLE001
        pass
    return {"gid": gid, "headline": headline, "body": body}


def _title_from_html(html: str) -> str | None:
    tm = TITLE_TAG_RE.search(html)
    if not tm:
        return None
    title = re.sub(r"<[^>]+>", "", tm.group(1)).strip()
    title = re.sub(r"^Limbus Company\s*-\s*", "", title, flags=re.I)
    title = re.sub(r"\s*-\s*Steam News(?: Hub)?\s*$", "", title, flags=re.I)
    return title.strip() or None


def _ids_compatible(requested: str, found: str) -> bool:
    if requested == found:
        return True
    try:
        return abs(int(requested) - int(found)) <= 1
    except ValueError:
        return False


def _fetch_news_api_images(
    appid: str,
    *,
    announcement_id: str | None = None,
    prefer_title: str | None = None,
) -> tuple[list[str], str | None, str | None]:
    url = (
        "https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/"
        f"?appid={appid}&count=50&maxlength=0&format=json"
    )
    try:
        status, body, _ = fetch(
            url,
            timeout=30.0,
            headers={"Accept": "application/json", "Accept-Language": "en"},
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[steam] news API failed: {exc}")
        return [], None, None
    if status != 200 or not body:
        return [], None, None
    try:
        data = json.loads(body.decode("utf-8"))
    except json.JSONDecodeError:
        return [], None, None

    items = ((data.get("appnews") or {}).get("newsitems")) or []
    if not isinstance(items, list):
        return [], None, None

    prefer_l = (prefer_title or "").strip().lower()
    ann = str(announcement_id or "").strip()
    best: dict[str, Any] | None = None
    best_score = -1
    for item in items:
        if not isinstance(item, dict):
            continue
        contents = str(item.get("contents") or "")
        imgs = _bbcode_images(contents)
        if not imgs:
            continue
        score = 0
        gid = str(item.get("gid") or "")
        title = str(item.get("title") or "")
        if ann and _ids_compatible(ann, gid):
            score += 200
        if prefer_l and title.strip().lower() == prefer_l:
            score += 100
        elif prefer_l and prefer_l in title.strip().lower():
            score += 40
        if score > best_score:
            best_score = score
            best = item

    # Never pick "whatever has the most images" — that stole older screenshots
    # for text-only notices when community HTML was a multi-card feed.
    if not best or best_score < 100:
        return [], None, None

    imgs = _bbcode_images(str(best.get("contents") or ""))
    title = str(best.get("title") or "") or None
    news_url = str(best.get("url") or "") or None
    return imgs, title, news_url


def _bbcode_images(contents: str) -> list[str]:
    out: list[str] = []
    for m in BBCODE_IMG_RE.finditer(contents):
        raw = m.group(1).strip()
        out.append(_normalize_clan_url(_expand_bbcode_img(raw)))
    return _dedupe_preserve(out)


def _expand_bbcode_img(raw: str) -> str:
    raw = raw.replace("{STEAM_CLAN_IMAGE}/", CLAN_IMAGE_BASES[0])
    raw = raw.replace(
        "{STEAM_CLAN_LOC_IMAGE}/",
        "https://cdn.akamai.steamstatic.com/steamcommunity/public/images/clans/",
    )
    if raw.startswith("//"):
        raw = "https:" + raw
    return raw


def _normalize_clan_url(url: str) -> str:
    # Prefer akamai host for Discord CDN hotlink stability.
    return re.sub(
        r"https://clan\.(?:fastly|akamai)\.steamstatic\.com/images/",
        CLAN_IMAGE_BASES[0],
        url,
        count=1,
        flags=re.I,
    )


def _dedupe_preserve(items: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not item or item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out
