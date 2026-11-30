from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote

from .http_util import fetch


VIDEO_ID_RE = re.compile(
    r"(?:youtube\.com/watch\?v=|youtu\.be/|youtube\.com/live/|\"videoId\"\s*:\s*\")([\w-]{11})"
)
IS_LIVE_RE = re.compile(r'"isLiveNow"\s*:\s*true')
VIDEO_DETAILS_RE = re.compile(
    r'"videoDetails"\s*:\s*(\{(?:[^{}]|\{(?:[^{}]|\{[^{}]*\})*\})*\})'
)
SIMPLE_TITLE_RE = re.compile(r'"title"\s*:\s*"((?:\\.|[^"\\])*)"')
SIMPLE_VIDEO_ID_RE = re.compile(r'"videoId"\s*:\s*"([\w-]{11})"')
CHANNEL_TITLE_RE = re.compile(r'"ownerChannelName"\s*:\s*"((?:\\.|[^"\\])*)"')

# Public WEB Innertube key (rotates rarely; used by yt-dlp / embed player).
INNERTUBE_WEB_KEY = "AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8"
INNERTUBE_WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def check_live(
    handle: str,
    channel_id: str | None = None,
    *,
    pending_ids: list[str] | None = None,
) -> dict[str, Any]:
    """
    Detect current / upcoming livestreams (not video premieres).

    Returns:
      {
        "live": dict|None,           # notify payload if live now
        "upcoming": list[dict],      # scheduled livestreams to watch
        "checked_ids": list[str],
      }
    Free stack: theystill.live → Innertube WEB player → HTML /live scrape.
    """
    handle = handle.lstrip("@")
    candidates: list[str] = []
    live_fast = _theystill_live(handle, channel_id)
    if live_fast and live_fast.get("video_id"):
        candidates.append(str(live_fast["video_id"]))

    for vid in _discover_video_ids(handle, channel_id):
        if vid not in candidates:
            candidates.append(vid)
    for vid in pending_ids or []:
        if vid and vid not in candidates:
            candidates.append(vid)

    live: dict[str, Any] | None = None
    upcoming: list[dict[str, Any]] = []
    checked: list[str] = []

    for video_id in candidates:
        info = classify_video(video_id, handle=handle)
        if not info:
            continue
        checked.append(video_id)
        status = info.get("status")
        if status == "live":
            # Prefer first confirmed live; fill title from fast path if needed.
            if live is None:
                live = info
                if live_fast and live_fast.get("video_id") == video_id:
                    live.setdefault("thumbnail_url", live_fast.get("thumbnail_url"))
        elif status == "upcoming_live":
            upcoming.append(info)

    # If theystill said live but player classification lagged, still trust it.
    if live is None and live_fast and live_fast.get("video_id"):
        live = live_fast

    # Last resort: old HTML isLiveNow parser (works on residential IPs).
    if live is None:
        html_live = _check_live_html(handle, channel_id)
        if html_live:
            live = html_live

    return {"live": live, "upcoming": upcoming, "checked_ids": checked}


def classify_video(video_id: str, *, handle: str = "") -> dict[str, Any] | None:
    """Classify a video via Innertube WEB player. Skips premieres."""
    data = _innertube_player(video_id)
    if not data:
        return None

    vd = data.get("videoDetails") or {}
    mf = ((data.get("microformat") or {}).get("playerMicroformatRenderer") or {})
    lbd = mf.get("liveBroadcastDetails") or {}
    playability = (data.get("playabilityStatus") or {}).get("status") or ""

    is_live_content = bool(vd.get("isLiveContent"))
    is_live = bool(vd.get("isLive")) or bool(lbd.get("isLiveNow"))
    is_upcoming = bool(vd.get("isUpcoming")) or playability == "LIVE_STREAM_OFFLINE"

    title = vd.get("title") or _text(mf.get("title")) or "Live stream"
    channel_title = vd.get("author") or handle
    thumb = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"

    base = {
        "video_id": video_id,
        "title": title,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "thumbnail_url": thumb,
        "channel_title": channel_title,
        "handle": handle,
        "is_live_content": is_live_content,
    }

    # Premiere / normal VOD: not a livestream broadcast.
    if not is_live_content:
        if is_upcoming or is_live:
            base["status"] = "premiere"
        else:
            base["status"] = "vod"
        return base

    if is_live:
        base["status"] = "live"
        return base
    if is_upcoming:
        base["status"] = "upcoming_live"
        if lbd.get("startTimestamp"):
            base["scheduled_start"] = lbd["startTimestamp"]
        return base

    # Ended livestream (replay) or unknown.
    if lbd.get("endTimestamp") or playability in ("OK", "UNPLAYABLE"):
        base["status"] = "ended"
        return base
    base["status"] = "unknown"
    return base


def _theystill_live(handle: str, channel_id: str | None) -> dict[str, Any] | None:
    """Free live-status API (no key). https://theystill.live/"""
    refs = []
    if channel_id:
        refs.append(channel_id)
    refs.append(handle)
    last_error: Exception | None = None
    for ref in refs:
        url = f"https://theystill.live/yt/{quote(ref)}"
        try:
            status, body, _ = fetch(
                url,
                timeout=20.0,
                headers={"Accept": "application/json"},
            )
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            continue
        if status != 200 or not body:
            continue
        try:
            data = json.loads(body.decode("utf-8"))
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict) or not data.get("live"):
            return None
        watch = str(data.get("url") or "")
        m = VIDEO_ID_RE.search(watch) or VIDEO_ID_RE.search(str(data.get("embed") or ""))
        if not m:
            continue
        video_id = m.group(1)
        return {
            "video_id": video_id,
            "title": "Live stream",
            "url": watch or f"https://www.youtube.com/watch?v={video_id}",
            "thumbnail_url": data.get("thumbnail")
            or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
            "channel_title": handle,
            "handle": handle,
            "status": "live",
            "source": "theystill",
        }
    if last_error:
        print(f"[youtube] theystill.live error: {last_error}")
    return None


def _innertube_player(video_id: str) -> dict[str, Any] | None:
    payload = {
        "context": {
            "client": {
                "clientName": "WEB",
                "clientVersion": "2.20250527.00.00",
                "hl": "en",
                "gl": "US",
                "userAgent": INNERTUBE_WEB_UA,
            }
        },
        "videoId": video_id,
    }
    url = (
        "https://www.youtube.com/youtubei/v1/player"
        f"?key={INNERTUBE_WEB_KEY}&prettyPrint=false"
    )
    try:
        status, body, _ = fetch(
            url,
            method="POST",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "User-Agent": INNERTUBE_WEB_UA,
                "Origin": "https://www.youtube.com",
                "Referer": f"https://www.youtube.com/watch?v={video_id}",
            },
            timeout=30.0,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[youtube] innertube player error for {video_id}: {exc}")
        return None
    if status != 200 or not body:
        return None
    try:
        data = json.loads(body.decode("utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or data.get("error"):
        return None
    return data


def _discover_video_ids(handle: str, channel_id: str | None) -> list[str]:
    """Pull candidate video IDs from public channel pages (live/upcoming)."""
    urls = [f"https://www.youtube.com/@{handle}/live"]
    if channel_id:
        urls.append(f"https://www.youtube.com/channel/{channel_id}/live")
    urls.append(f"https://www.youtube.com/@{handle}/streams")

    found: list[str] = []
    seen: set[str] = set()
    for url in urls:
        try:
            status, body, final_url = fetch(url, timeout=30.0)
        except Exception:
            continue
        if status != 200 or not body:
            continue
        html = body.decode("utf-8", errors="replace")
        # Prefer canonical id from redirected /live → watch URL.
        for m in VIDEO_ID_RE.finditer(final_url):
            vid = m.group(1)
            if vid not in seen:
                seen.add(vid)
                found.append(vid)
        # Upcoming / live badges near videoIds in streams shelf.
        for m in re.finditer(
            r'"videoId"\s*:\s*"([\w-]{11})"[^}]{0,400}?"(?:isLive|isUpcoming|upcomingEventData)"',
            html,
        ):
            vid = m.group(1)
            if vid not in seen:
                seen.add(vid)
                found.append(vid)
        for m in re.finditer(
            r'"(?:isLive|isUpcoming|upcomingEventData)"[^}]{0,400}?"videoId"\s*:\s*"([\w-]{11})"',
            html,
        ):
            vid = m.group(1)
            if vid not in seen:
                seen.add(vid)
                found.append(vid)
        # Fallback: first videoId on /live page only.
        if "/live" in url and not found:
            m = SIMPLE_VIDEO_ID_RE.search(html)
            if m and m.group(1) not in seen:
                seen.add(m.group(1))
                found.append(m.group(1))
    return found[:8]


def _check_live_html(handle: str, channel_id: str | None = None) -> dict[str, Any] | None:
    """Legacy HTML isLiveNow scrape (often blocked on datacenter IPs)."""
    candidates = [f"https://www.youtube.com/@{handle}/live"]
    if channel_id:
        candidates.append(f"https://www.youtube.com/channel/{channel_id}/live")

    last_error: Exception | None = None
    for url in candidates:
        try:
            status, body, final_url = fetch(url, timeout=30.0)
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            continue
        if status != 200 or not body:
            continue
        html = body.decode("utf-8", errors="replace")
        live = _parse_live_html(html, final_url=final_url, handle=handle)
        if live:
            return live
        # Try next candidate instead of bailing on first offline-looking page.
    if last_error:
        raise RuntimeError(f"YouTube live check failed for @{handle}: {last_error}") from last_error
    return None


def _parse_live_html(html: str, *, final_url: str, handle: str) -> dict[str, Any] | None:
    if not IS_LIVE_RE.search(html):
        if "/watch" not in final_url and "/live/" not in final_url:
            return None
        if '"isLive":true' not in html and '"isLiveContent":true' not in html:
            return None

    video_id = None
    title = None
    channel_title = None

    m = VIDEO_DETAILS_RE.search(html)
    if m:
        try:
            blob = m.group(1)
            vid = re.search(r'"videoId"\s*:\s*"([\w-]{11})"', blob)
            tit = re.search(r'"title"\s*:\s*"((?:\\.|[^"\\])*)"', blob)
            ch = re.search(r'"author"\s*:\s*"((?:\\.|[^"\\])*)"', blob)
            if vid:
                video_id = vid.group(1)
            if tit:
                title = _unescape_json_str(tit.group(1))
            if ch:
                channel_title = _unescape_json_str(ch.group(1))
        except Exception:
            pass

    if not video_id:
        m = SIMPLE_VIDEO_ID_RE.search(html)
        if m:
            video_id = m.group(1)
    if not video_id:
        m = VIDEO_ID_RE.search(final_url) or VIDEO_ID_RE.search(html)
        if m:
            video_id = m.group(1)
    if not video_id:
        return None

    if not title:
        m = SIMPLE_TITLE_RE.search(html)
        if m:
            title = _unescape_json_str(m.group(1))
    if not channel_title:
        m = CHANNEL_TITLE_RE.search(html)
        if m:
            channel_title = _unescape_json_str(m.group(1))

    if not IS_LIVE_RE.search(html) and '"isLive":true' not in html:
        if "/watch" not in final_url:
            return None

    return {
        "video_id": video_id,
        "title": title or "Live stream",
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "thumbnail_url": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
        "channel_title": channel_title or handle,
        "handle": handle,
        "status": "live",
    }


def _text(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        runs = value.get("runs")
        if isinstance(runs, list):
            return "".join(str(r.get("text") or "") for r in runs if isinstance(r, dict)) or None
        simple = value.get("simpleText")
        if isinstance(simple, str):
            return simple
    return None


def _unescape_json_str(value: str) -> str:
    try:
        return json.loads(f'"{value}"')
    except Exception:
        return value.encode("utf-8").decode("unicode_escape", errors="replace")
