from __future__ import annotations

import json
import mimetypes
import time
from typing import Any
from urllib.parse import urlparse

from .http_util import fetch, post_json, post_multipart


def send_webhook(
    webhook_url: str,
    *,
    content: str | None = None,
    embeds: list[dict[str, Any]] | None = None,
    username: str | None = None,
    avatar_url: str | None = None,
    retries: int = 3,
) -> None:
    payload: dict[str, Any] = {}
    if content:
        payload["content"] = content[:2000]
    if embeds:
        payload["embeds"] = embeds[:10]
    if username:
        payload["username"] = username[:80]
    if avatar_url:
        payload["avatar_url"] = avatar_url

    if not payload.get("content") and not payload.get("embeds"):
        raise ValueError("Discord webhook needs content or embeds")

    last_error: Exception | None = None
    for attempt in range(retries):
        status, body = post_json(webhook_url, payload, timeout=30.0)
        if status in (200, 204):
            return
        if status == 429:
            wait = 2.0
            try:
                wait = float(json.loads(body.decode("utf-8")).get("retry_after", 2))
            except Exception:
                pass
            time.sleep(min(max(wait, 1.0), 30.0))
            continue
        last_error = RuntimeError(f"Discord webhook HTTP {status}: {body[:300]!r}")
        time.sleep(1.5 * (attempt + 1))
    raise last_error or RuntimeError("Discord webhook failed")


def send_webhook_files(
    webhook_url: str,
    *,
    files: list[tuple[str, str, bytes]],
    content: str | None = None,
    embeds: list[dict[str, Any]] | None = None,
    username: str | None = None,
    avatar_url: str | None = None,
    retries: int = 3,
) -> None:
    """Send one album message (max 10 files). Order of files is preserved."""
    if not files:
        raise ValueError("Discord webhook files payload is empty")
    if len(files) > 10:
        raise ValueError("Discord webhook allows at most 10 files per message")

    payload: dict[str, Any] = {}
    if content:
        payload["content"] = content[:2000]
    if embeds:
        payload["embeds"] = embeds[:10]
    if username:
        payload["username"] = username[:80]
    if avatar_url:
        payload["avatar_url"] = avatar_url
    if not payload:
        payload["content"] = ""

    last_error: Exception | None = None
    for attempt in range(retries):
        status, body = post_multipart(
            webhook_url,
            payload=payload,
            files=files,
            timeout=120.0,
        )
        if status in (200, 204):
            return
        if status == 429:
            wait = 2.0
            try:
                wait = float(json.loads(body.decode("utf-8")).get("retry_after", 2))
            except Exception:
                pass
            time.sleep(min(max(wait, 1.0), 30.0))
            continue
        last_error = RuntimeError(f"Discord webhook files HTTP {status}: {body[:300]!r}")
        time.sleep(1.5 * (attempt + 1))
    raise last_error or RuntimeError("Discord webhook files failed")


def download_image_files(
    image_urls: list[str],
    *,
    max_bytes: int = 24 * 1024 * 1024,
) -> list[tuple[str, str, bytes]]:
    """Download images in order for Discord album upload. Skips oversized/failed."""
    out: list[tuple[str, str, bytes]] = []
    for index, image_url in enumerate(image_urls, start=1):
        try:
            status, body, _ = fetch(image_url, timeout=60.0)
        except Exception as exc:  # noqa: BLE001
            print(f"[media] download failed ({index}): {exc}")
            continue
        if status != 200 or not body:
            print(f"[media] download HTTP {status} ({index})")
            continue
        if len(body) > max_bytes:
            print(f"[media] skip oversized image ({index}): {len(body)} bytes")
            continue
        path = urlparse(image_url).path
        ext = path.rsplit(".", 1)[-1].lower() if "." in path else "png"
        if ext not in {"png", "jpg", "jpeg", "gif", "webp"}:
            ext = "png"
        content_type = mimetypes.types_map.get(f".{ext}", "application/octet-stream")
        if ext == "jpg":
            content_type = "image/jpeg"
        filename = f"{index:02d}.{ext}"
        out.append((filename, content_type, body))
    return out


def send_image_albums(
    webhook_url: str,
    *,
    image_urls: list[str],
    source_url: str | None = None,
    username: str = "Limbus Images",
    batch_size: int = 10,
) -> int:
    """
    Download images and post as Discord attachment albums.
    Message body is only the source link (<> = no preview); no title/text.
    Batches of `batch_size` (Discord max 10), order preserved across messages.
    Returns number of Discord messages sent.
    """
    if not image_urls:
        return 0

    files = download_image_files(image_urls)
    if not files:
        raise RuntimeError("Failed to download any images for album upload")

    # <> suppresses Discord link preview while keeping the URL clickable.
    content = f"<{source_url}>" if source_url else ""
    batch_size = max(1, min(int(batch_size), 10))
    batches = [files[i : i + batch_size] for i in range(0, len(files), batch_size)]
    sent = 0
    for batch_index, batch in enumerate(batches):
        send_webhook_files(
            webhook_url,
            files=batch,
            # Link only on the first batch; later batches are photos only.
            content=content if batch_index == 0 else "",
            username=username,
        )
        sent += 1
        # Small gap between album messages to reduce 429s.
        if batch_index + 1 < len(batches):
            time.sleep(0.7)
    return sent


def send_steam_news_albums(
    webhook_url: str,
    news: dict[str, Any],
    *,
    username: str = "Limbus Steam News",
    batch_size: int = 10,
) -> int:
    """Steam news helper around send_image_albums."""
    return send_image_albums(
        webhook_url,
        image_urls=list(news.get("images") or []),
        source_url=str(news.get("url") or "") or None,
        username=username,
        batch_size=batch_size,
    )


def tweet_photo_urls(post: dict[str, Any]) -> list[str]:
    """Ordered photo URLs from a tweet-like post."""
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


def tweet_embed(
    post: dict[str, Any],
    color: int,
    *,
    image_url: str | None = None,
    include_preview: bool = True,
) -> dict[str, Any]:
    author = post.get("author") or {}
    name = author.get("name") or author.get("screen_name") or "X"
    handle = author.get("screen_name") or ""
    avatar = author.get("avatar_url")
    text = (post.get("text") or "").strip() or "(media)"
    url = post.get("url") or ""

    prefix = ""
    if post.get("reposted_by"):
        prefix = "🔁 Repost\n"
    elif post.get("replying_to"):
        prefix = "💬 Reply\n"

    embed: dict[str, Any] = {
        "description": f"{prefix}{text}"[:4096],
        "url": url,
        "color": color,
        "author": {
            "name": f"{name} (@{handle})" if handle else name,
            "url": author.get("url") or (f"https://x.com/{handle}" if handle else url),
        },
    }
    if avatar:
        embed["author"]["icon_url"] = avatar

    preview = image_url
    if include_preview and not preview:
        photos = tweet_photo_urls(post)
        media = post.get("media") or {}
        videos = media.get("videos") or []
        if photos:
            preview = photos[0]
        elif videos:
            preview = videos[0].get("thumbnail_url")
        elif (media.get("all") or []):
            first = media["all"][0]
            preview = first.get("thumbnail_url") or first.get("url")
    if include_preview and preview:
        embed["image"] = {"url": preview}

    if post.get("created_at"):
        # Discord expects ISO8601; FxTwitter uses "Fri Nov 20 ..." — leave as footer.
        embed["footer"] = {"text": f"X · {post['created_at']}"}

    return embed


def tweet_embeds(post: dict[str, Any], color: int) -> list[dict[str, Any]]:
    """
    Webhook gallery: Discord merges embeds that share the same url and shows
    each embed image. Used when photo files cannot be uploaded.
    """
    photos = tweet_photo_urls(post)
    if not photos:
        return [tweet_embed(post, color)]

    url = post.get("url") or ""
    embeds = [tweet_embed(post, color, image_url=photos[0])]
    for photo_url in photos[1:10]:
        extra: dict[str, Any] = {"image": {"url": photo_url}}
        if url:
            extra["url"] = url
        embeds.append(extra)
    return embeds


def youtube_live_embed(live: dict[str, Any], color: int) -> dict[str, Any]:
    title = live.get("title") or "Live stream"
    url = live.get("url") or ""
    channel = live.get("channel_title") or live.get("handle") or "YouTube"
    thumb = live.get("thumbnail_url")

    embed: dict[str, Any] = {
        "title": f"🔴 LIVE: {title}"[:256],
        "url": url,
        "description": f"**{channel}** сейчас в эфире",
        "color": color,
    }
    if thumb:
        embed["image"] = {"url": thumb}
    return embed

