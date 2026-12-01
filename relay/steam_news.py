from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlparse

from .http_util import fetch


STEAM_URL_RE = re.compile(
    r"https?://(?:store\.steampowered\.com/news/app/(\d+)/view/(\d+)"
    r"|steamcommunity\.com/(?:app|games)/(\d+)/announcements/detail/(\d+)"
    r"|steamcommunity\.com/gid/\d+/announcements/detail/(\d+))",
    re.I,
)
IMG_SRC_RE = re.compile(
    r'<img[^>]+src="(https://clan\.[^"]+/images/\d+/[a-f0-9]+\.(?:png|jpe?g|gif|webp))"',
    re.I,
)
BBCODE_IMG_RE = re.compile(
    r"\[img\]\s*(\{STEAM_CLAN_(?:LOC_)?IMAGE\}/[^\s\[\]]+|https?://[^\s\[\]]+)\s*\[/img\]",
    re.I,
)
CARD_TEXT_RE = re.compile(
    r'<div class="apphub_CardTextContent">(.*?)</div>',
    re.I | re.S,
)
CARD_TITLE_RE = re.compile(
    r'<div class="apphub_CardContentNewsTitle">(.*?)</div>',
    re.I | re.S,
)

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
    Fetch English Steam news images in document order.

    Primary: steamcommunity announcement page (?l=english) card body.
    Fallback: ISteamNews GetNewsForApp BBCode (English feed).
    Returns None when no images (caller should skip webhook).
    """
    title = None
    images: list[str] = []
    resolved_url = (
        source_url
        or (
            f"https://store.steampowered.com/news/app/{appid}/view/{announcement_id}"
            if appid
            else f"https://steamcommunity.com/announcements/detail/{announcement_id}"
        )
    )

    community = _fetch_community_images(appid, announcement_id)
    if community:
        title = community.get("title") or title
        images = list(community.get("images") or [])
        if community.get("url"):
            resolved_url = str(community["url"])

    if appid:
        api_images, api_title, api_url = _fetch_news_api_images(
            appid,
            prefer_title=title,
            prefer_images=images,
        )
        if api_images:
            # Prefer API BBCode body when it lines up with the announcement page.
            if not images or _is_prefix_match(api_images, images):
                images = api_images
            if api_title:
                title = api_title
            # Keep store/community announcement URL from the page when available.

    images = _dedupe_preserve(images)[:10]
    if not images:
        return None

    return {
        "title": title or "Steam news",
        "url": resolved_url,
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


def _fetch_community_images(appid: str, announcement_id: str) -> dict[str, Any] | None:
    candidates = []
    if appid:
        candidates.append(
            f"https://steamcommunity.com/app/{appid}/announcements/detail/{announcement_id}?l=english"
        )
        candidates.append(
            f"https://steamcommunity.com/games/{appid}/announcements/detail/{announcement_id}?l=english"
        )
    candidates.append(
        f"https://store.steampowered.com/news/app/{appid}/view/{announcement_id}?l=english"
        if appid
        else ""
    )
    candidates = [u for u in candidates if u]

    for url in candidates:
        try:
            status, body, final = fetch(
                url,
                timeout=30.0,
                headers={
                    "Accept": "text/html,application/xhtml+xml",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Cookie": STEAM_COOKIE,
                },
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[steam] fetch failed {url}: {exc}")
            continue
        if status != 200 or not body:
            continue
        html = body.decode("utf-8", errors="replace")
        title = None
        tm = CARD_TITLE_RE.search(html)
        if tm:
            title = re.sub(r"<[^>]+>", "", tm.group(1)).strip()

        images: list[str] = []
        card = CARD_TEXT_RE.search(html)
        if card:
            images = [m.group(1) for m in IMG_SRC_RE.finditer(card.group(1))]
        if not images:
            # Fallback: first contiguous clan-image streak from HTML (less precise).
            images = [m.group(1) for m in IMG_SRC_RE.finditer(html)]
            images = _dedupe_preserve(images)[:10]

        images = [_normalize_clan_url(u) for u in _dedupe_preserve(images)]
        if images:
            return {"title": title, "images": images, "url": final or url}
    return None


def _fetch_news_api_images(
    appid: str,
    *,
    prefer_title: str | None = None,
    prefer_images: list[str] | None = None,
) -> tuple[list[str], str | None, str | None]:
    url = (
        "https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/"
        f"?appid={appid}&count=30&maxlength=0&format=json"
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

    ranked: list[tuple[int, dict[str, Any]]] = []
    prefer_l = (prefer_title or "").strip().lower()
    prefer_files = {
        urlparse(u).path.rsplit("/", 1)[-1] for u in (prefer_images or []) if u
    }
    for item in items:
        if not isinstance(item, dict):
            continue
        contents = str(item.get("contents") or "")
        imgs = _bbcode_images(contents)
        if not imgs:
            continue
        score = 0
        title = str(item.get("title") or "")
        if prefer_l and title.strip().lower() == prefer_l:
            score += 100
        elif prefer_l and prefer_l in title.strip().lower():
            score += 50
        img_files = [urlparse(u).path.rsplit("/", 1)[-1] for u in imgs]
        if prefer_files:
            overlap = sum(1 for f in img_files if f in prefer_files)
            score += overlap * 10
            if img_files and prefer_images and _is_prefix_match(imgs, prefer_images):
                score += 80
        score += min(len(imgs), 10)
        ranked.append((score, item))

    if not ranked:
        return [], None, None
    ranked.sort(key=lambda x: x[0], reverse=True)
    best = ranked[0][1]
    # Require a meaningful match when we already have page images/title.
    if (prefer_title or prefer_images) and ranked[0][0] < 50:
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
    raw = raw.replace("{STEAM_CLAN_LOC_IMAGE}/", "https://cdn.akamai.steamstatic.com/steamcommunity/public/images/clans/")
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


def _is_prefix_match(prefix: list[str], full: list[str]) -> bool:
    if not prefix:
        return False
    pref_files = [urlparse(u).path.rsplit("/", 1)[-1] for u in prefix]
    full_files = [urlparse(u).path.rsplit("/", 1)[-1] for u in full]
    return full_files[: len(pref_files)] == pref_files


def _dedupe_preserve(items: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not item or item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out
